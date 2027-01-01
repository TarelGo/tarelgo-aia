# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — pinterest-connector: Pinterest via the official v5 API
with a per-account transport switch (Plugin API 1.4).

Two connection modes, chosen PER ACCOUNT in the `pin_accounts_json`
secret — never globally:

    direct   — plain HTTPS to api.pinterest.com through ctx.http; the
               OAuth token rides the Authorization header only.
    dolphin  — the same operations routed through the local bridge
               sidecar: the bridge resolves the account's Dolphin Anty
               profile and performs the call THROUGH THAT PROFILE'S
               PROXY (IP consistency), carries the binary image POST
               the kernel transport cannot, and can drive pinterest.com
               pages over CDP. Account pools live here.

Both transports implement the same connect / execute / disconnect seam —
callers never learn which mode is in play.

Token lifecycle: the refresh_token grant at /v5/oauth/token (Basic auth
of the client credentials) answers with `expires_in`; the connector
caches token + absolute expiry in the fs jail (`token_expires_at` feeds
connector-guard horizon alerts), auto-refreshes inside the margin, and
retries ONCE after a forced 401 refresh; `pin_refresh_token` forces it.

Rate guards (local, per account, in the fs jail): the official numeric
ceiling is NOT public — Pinterest meters per app, per token and per
endpoint — so the guards are CONFIGURABLE, not invented: pin_per_hour
(default 30) and pin_daily (default 300) count STATE-CHANGING calls,
tips say "tune to your app's limits". 429s back off on READS only;
WRITES refuse loudly on the first hit (a blind retry would double-pin).

pin_create takes ONE image source, honestly routed: image_url (public
PULL, both modes) or image_path (INSIDE the fs jail) / image_base64 —
carried by the bridge as media_source image_base64 (dolphin ONLY; direct
mode refuses IMAGE_SOURCE_REQUIRES_BRIDGE + the exact start command).
Pinterest has no general webhooks — NO ingest permission, no pretense.

Security posture: tokens live only in the Fernet-encrypted
`pin_accounts_json` secret (plus the fs-jail refresh cache), scrubbed
from every error, log and journal line; dolphin mode stores NO proxy
credentials (the bridge reads them from Anty at call time); the API
host is FIXED (api.pinterest.com); composition happens in trees —
pools ride Dolphin profiles via the bridge sidecar shipped here.
"""
import base64
import functools
import json
import os
import sqlite3
import time
import urllib.parse
from contextlib import closing

CTX = None

API_HOST = "api.pinterest.com"
OAUTH_PATH = "v5/oauth/token"
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8085"
EVENTS_JOURNAL = "events.jsonl"
AUDIT_FILE = "audit.jsonl"
AUDIT_STAMP = "tarelgo:pinterest-connector:v1"
STATE_DB = "state.db"
JOURNAL_LINE_CAP = 3000
JOURNAL_MAX_LINES = 4000              # rotate-by-trim threshold
JOURNAL_TRIM_TO = 2500
AUDIT_LINE_CAP = 4000
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)      # exponential ladder, READS only
MAX_ACCOUNTS = 50
DEFAULT_PER_HOUR, DEFAULT_DAILY = 30, 300   # spec defaults, honest tips
TOKEN_MARGIN_S = 3600                 # refresh 1 h before expiry
DEFAULT_TOKEN_TTL_S = 30 * 86400      # only used if expires_in missing
MAX_IMAGE_BYTES = 10 * 1024 * 1024    # binary route cap (10 MB)
PIN_FIELDS = ("id,created_at,link,title,description,board_id,"
              "board_section_id,media")
BOARD_FIELDS = "id,name,description,owner,privacy,created_at,counts"
ANALYTICS_METRICS_DEFAULT = "IMPRESSION,OUTBOUND_CLICK,REPIN"
ANALYTICS_DAYS_DEFAULT = 30           # window back from end_date
ACC_FIELDS = ("access_token", "refresh_token", "client_id",
              "client_secret", "user_id", "profile_id")  # never log these
_BRIDGE_START = "python bridge/main.py serve --host 127.0.0.1 --port 8085"
_SQL_TOKENS = ("CREATE TABLE IF NOT EXISTS tokens("
               " key TEXT PRIMARY KEY, token TEXT, expires REAL,"
               " refresh TEXT DEFAULT '')")


def _cfg(key: str, default: str = "") -> str:
    try:
        val = CTX.config(key) if CTX else ""
    except Exception:  # noqa: BLE001 — undeclared key on an old kernel
        return default
    return str(val).strip() or default


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret is a config error
        return ""


def _int_cfg(key: str, default: int, lo: int = 1, hi: int = 1_000_000) -> int:
    try:
        return max(lo, min(hi, int(float(_cfg(key, str(default))))))
    except (TypeError, ValueError):
        return default


def _bridge_url() -> str:
    base = _cfg("pin_bridge_url", DEFAULT_BRIDGE_URL).rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    return base


def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — tests patch this; production goes through
    ctx.http (host allowlist enforced by the kernel)."""
    return CTX.http(method, url, headers=headers or {}, body=body, timeout=15.0)


def _txt(params: dict, key: str, run_ctx: dict) -> str:
    """Param text with the {text} draft-substitution convention."""
    return str(params.get(key) or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()


def _tokens() -> list[str]:
    """Every credential that must never appear in an output string."""
    out = []
    for acc in (_accounts()[1] or {}).values():
        out.extend(str(acc[k]) for k in ("access_token", "refresh_token",
                                         "client_secret") if acc.get(k))
    if _secret("pin_bridge_token"):
        out.append(_secret("pin_bridge_token"))
    if CTX is not None:
        try:
            with _token_db() as con, con:
                con.execute(_SQL_TOKENS)
                rows = con.execute("SELECT token, refresh FROM tokens") \
                    .fetchall() or []
                out.extend(str(v) for r in rows for v in r if v)
        except Exception:  # noqa: BLE001 — scrubbing is best-effort
            pass
    return out


def _scrub(text: str) -> str:
    out = str(text)
    for tok in _tokens():
        if tok:
            out = out.replace(tok, "***")
    return out[:400]


def _accounts() -> tuple[str, dict]:
    """(error, pool) — pin_accounts_json: {key: {connection_mode,
    access_token, refresh_token, client_id, client_secret, user_id,
    profile_id}}."""
    raw = _secret("pin_accounts_json")
    if not raw:
        return ("BAD_CONFIG: no pin_accounts_json secret — fill the account "
                "pool on the Plugins page (see the plugin README)", {})
    try:
        data = json.loads(raw)
    except ValueError:
        return ("BAD_CONFIG: pin_accounts_json is not valid JSON", {})
    if not isinstance(data, dict) or not data:
        return ("BAD_CONFIG: pin_accounts_json must be a non-empty object "
                "of account entries", {})
    pool = {}
    for key, val in list(data.items())[:MAX_ACCOUNTS]:
        if not isinstance(val, dict):
            continue
        mode = str(val.get("connection_mode") or "direct").strip().lower()
        acc = {"key": str(key)[:64],
               "connection_mode": mode if mode in ("direct", "dolphin")
               else "direct"}
        for field in ACC_FIELDS:
            acc[field] = str(val.get(field) or "").strip()
        pool[acc["key"]] = acc
    if not pool:
        return ("BAD_CONFIG: pin_accounts_json has no valid account entries",
                {})
    return "", pool


def _pick_account(params: dict, pool: dict) -> tuple[dict, str]:
    asked = str(params.get("account") or "").strip()
    if not asked:
        return pool[next(iter(pool))], ""
    if asked in pool:
        return pool[asked], ""
    return {}, (f"BAD_CONFIG: account '{asked[:40]}' is not in "
                "pin_accounts_json — known: "
                + ", ".join(list(pool)[:10]))


def _direct_limit_state(pool: dict) -> dict:
    """(count of direct accounts, limit, policy) — the built-in rule that
    keeps 'direct' for ONE trusted account and pushes pools to dolphin."""
    count = sum(1 for a in pool.values() if a["connection_mode"] == "direct")
    limit = _int_cfg("pin_direct_accounts_limit", 1, 1, 1000)
    policy = _cfg("pin_direct_mode_policy", "refuse").strip().lower()
    policy = policy if policy in ("refuse", "warn") else "refuse"
    return {"count": count, "limit": limit, "policy": policy,
            "over_limit": count > limit}


def _token_db():
    return closing(sqlite3.connect(CTX.data_path(STATE_DB), timeout=15))


def _cached_row(account_key: str) -> tuple:
    """(token, expires, refresh) cached in the fs jail; the token slot
    is empty inside the refresh margin, expires stays honest."""
    if CTX is None:
        return "", 0.0, ""
    try:
        with _token_db() as con, con:
            con.execute(_SQL_TOKENS)
            row = con.execute("SELECT token, expires, refresh FROM tokens "
                              "WHERE key=?", ["pin:" + account_key]).fetchone()
            if not row:
                return "", 0.0, ""
            stale = float(row[1] or 0) <= time.time() + TOKEN_MARGIN_S
            return ("" if stale else str(row[0] or ""),
                    float(row[1] or 0), str(row[2] or ""))
    except Exception:  # noqa: BLE001 — cache is an optimization
        return "", 0.0, ""


def _store_cached_token(account_key: str, token: str, refresh: str,
                        ttl_s: float) -> None:
    if CTX is None or not token:
        return
    try:
        with _token_db() as con, con:
            con.execute(_SQL_TOKENS)
            con.execute("INSERT INTO tokens(key, token, expires, refresh) "
                        "VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                        "token=excluded.token, expires=excluded.expires, "
                        "refresh=COALESCE(NULLIF(excluded.refresh,''),"
                        "tokens.refresh)",
                        ["pin:" + account_key, token,
                         time.time() + max(60.0, float(ttl_s)), refresh])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass


def _refresh_token(account: dict, refresh_token: str) -> dict:
    """POST /v5/oauth/token (refresh_token grant, Basic auth of the
    client credentials) -> {ok, error?, access_token?, expires_in?}."""
    if (not account["client_id"] or not account["client_secret"]
            or not refresh_token):
        return {"ok": False, "error": _scrub(
            f"BAD_CONFIG: account '{account['key']}' needs client_id, "
            "client_secret and a refresh_token for the refresh_token grant "
            "(Basic auth of client_id:client_secret) — paste them from the "
            "OAuth flow or re-authorize the account")}
    basic = base64.b64encode(
        f"{account['client_id']}:{account['client_secret']}".encode()).decode()
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    resp = _http("POST", f"https://{API_HOST}/{OAUTH_PATH}",
                 headers={"Authorization": f"Basic {basic}", "Content-Type":
                          "application/x-www-form-urlencoded"},
                 body=urllib.parse.urlencode(form))
    try:
        data = json.loads(resp.get("text") or "{}")
    except ValueError:
        data = {}
    if not resp.get("ok"):
        return {"ok": False, "error": _scrub(f"token refresh failed (HTTP "
                f"{resp.get('status')}): {str(data)[:200]}")}
    token = str((data or {}).get("access_token") or "").strip()
    if not token:
        return {"ok": False, "error": _scrub("token refresh answered "
                f"without an access_token: {str(data)[:200]}")}
    expires_in = int((data or {}).get("expires_in") or DEFAULT_TOKEN_TTL_S)
    _store_cached_token(account["key"], token,
                        str((data or {}).get("refresh_token") or "").strip(),
                        max(60, expires_in - TOKEN_MARGIN_S))
    _journal("token_refreshed", account=account["key"],
             ttl_hours=round(expires_in / 3600, 1))
    _audit("token.refresh", account=account["key"],
           ttl_hours=round(expires_in / 3600, 1))
    return {"ok": True, "access_token": token, "expires_in": expires_in}


def _effective_token(account: dict) -> str:
    """Freshest token: cache -> auto-refresh -> secret."""
    cached = _cached_row(account["key"])[0]
    if cached:
        return cached
    rt = _cached_row(account["key"])[2] or account["refresh_token"]
    if rt and not _refresh_token(account, rt).get("ok"):
        CTX.log("warn", f"auto refresh failed for '{account['key']}'")
    return _cached_row(account["key"])[0] or account["access_token"]


def _journal(note: str, **fields) -> None:
    if CTX is None:
        return
    try:
        path = CTX.data_path(EVENTS_JOURNAL)
        line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "note": note}
        line.update(fields)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False)[:JOURNAL_LINE_CAP]
                     + "\n")
        with open(path, "r", encoding="utf-8") as fh:
            rows = fh.readlines()
        if len(rows) > JOURNAL_MAX_LINES:  # rotate-by-trim (house rule)
            tmp = str(path) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.writelines(rows[-JOURNAL_TRIM_TO:])
            os.replace(tmp, path)
    except Exception:  # noqa: BLE001 — the journal is best-effort
        pass


def _audit(note: str, **fields) -> None:
    """One audit.jsonl line per state-changing op (guard pattern)."""
    if CTX is None:
        return
    try:
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
              "origin": "tarelgo", "plugin": "pinterest-connector",
              "stamp": AUDIT_STAMP, "event": note}
        record.update(fields)
        with open(CTX.data_path(AUDIT_FILE), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False)[:AUDIT_LINE_CAP]
                     + "\n")
    except Exception:  # noqa: BLE001 — audit is best-effort
        pass


def _emit(event: str, data: dict) -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit(event, data)
    except Exception:  # noqa: BLE001 — event bus is API 2.0+
        pass
    CTX.log("info", f"{event}: {json.dumps(data, ensure_ascii=False)[:160]}")


def _set_vars(run_ctx: dict, data: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["pin"] = data
    except Exception:  # noqa: BLE001
        pass


class DirectTransport:
    """api.pinterest.com through ctx.http — fixed host, Bearer only."""

    kind = "direct"

    def api_call(self, method: str, path: str, *, query=None,
                 json_body=None) -> dict:
        url = f"https://{API_HOST}/{str(path).lstrip('/')}"
        params = dict(query or {})
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {_current_token()}"}
        body = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(json_body, ensure_ascii=False)
        return _http(method.upper(), url, headers=headers, body=body)


class DolphinTransport:
    """api.pinterest.com THROUGH the account's Dolphin profile proxy —
    the loopback bridge does the proxied call and the binary image POST;
    it resolves the proxy from the Anty profile at call time."""

    kind = "dolphin"

    def __init__(self, account: dict):
        self.account = account

    def _bridge_post(self, endpoint: str, payload: dict) -> dict:
        url = f"{_bridge_url()}{endpoint}"
        headers = {"Content-Type": "application/json"}
        token = _secret("pin_bridge_token")
        if token:
            headers["X-Bridge-Token"] = token
        return _http("POST", url, headers=headers,
                     body=json.dumps(payload, ensure_ascii=False))

    def _bridge_result(self, resp: dict, dead_error: str) -> dict:
        """Normalize a bridge answer (dead bridge / auth / pass-through)."""
        status = int(resp.get("status") or 0)
        if resp.get("error") and not status:
            return {"ok": False, "status": 0, "data": None,
                    "error": dead_error, "text": ""}
        try:
            data = json.loads(resp.get("text") or "{}")
        except ValueError:
            data = {}
        if data.get("code") == "BRIDGE_AUTH":
            # the bridge's own refusal; a Pinterest 401 passes through so
            # the refresh ladder can run
            return {"ok": False, "status": 0, "data": None,
                    "error": "DOLPHIN_UNAVAILABLE: bridge rejected the "
                             "X-Bridge-Token (set the same token in the "
                             "pin_bridge_token secret and TARELGO_BRIDGE_TOKEN"
                             " env of the bridge)", "text": ""}
        return {"ok": bool(resp.get("ok")), "status": status, "data": data,
                "text": str(resp.get("text") or ""), "error": "",
                "token_invalid": status == 401}

    def api_call(self, method: str, path: str, *, query=None,
                 json_body=None) -> dict:
        resp = self._bridge_post("/api", {
            "method": method.upper(), "path": str(path).lstrip("/"),
            "query": query or {}, "json_body": json_body,
            "access_token": _current_token(),
            "profile_id": self.account.get("profile_id")})
        return self._bridge_result(resp, "DOLPHIN_UNAVAILABLE: the Pinterest "
                                   f"bridge is not reachable at {_bridge_url()}"
                                   f" — start it on the Anty host: {_BRIDGE_START}")

    def pin_image(self, media_source: dict, body: dict) -> dict:
        """Binary image POST: the bridge POSTs /v5/pins (media_source as
        image_base64) through the profile's proxy."""
        resp = self._bridge_post("/pin_image", {
            "access_token": _current_token(),
            "body": dict(body, media_source=media_source),
            "profile_id": self.account.get("profile_id")})
        return self._bridge_result(
            resp, "DOLPHIN_UNAVAILABLE: the Pinterest bridge is not "
            f"reachable at {_bridge_url()} — {_BRIDGE_START}")


def _current_token() -> str:
    return globals().get("_ACTIVE_TOKEN", "")


def _connect(params: dict) -> tuple[dict, object, str]:
    """connect(): validate config, apply the direct-mode pool rule, select
    the transport by the account's connection_mode. Returns
    (account, transport, error)."""
    err, pool = _accounts()
    if err:
        return {}, None, err
    account, err = _pick_account(params, pool)
    if err:
        return {}, None, err
    state = _direct_limit_state(pool)
    if account["connection_mode"] == "direct":
        if state["over_limit"] and state["policy"] == "refuse":
            _journal("direct_mode_refused", account=account["key"],
                     count=state["count"], limit=state["limit"])
            _emit("custom.pinterest.refused",
                  {"code": "DIRECT_MODE_LIMIT", "account": account["key"]})
            return {}, None, (f"DIRECT_MODE_LIMIT: {state['count']} accounts "
                              f"run in direct mode (limit {state['limit']}) — "
                              "mass work without browser isolation gets "
                              "accounts blocked; switch the pool to dolphin "
                              "or raise pin_direct_accounts_limit deliberately")
        if not account["access_token"] and not _cached_row(account["key"])[0]:
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has "
                              "no access_token — paste one from the OAuth "
                              "flow (access_token + refresh_token)")
        if state["over_limit"]:
            CTX.log("warn", f"direct-mode over limit ({state['count']}/"
                            f"{state['limit']}) on '{account['key']}' "
                            "— policy=warn, proceeding")
        globals()["_ACTIVE_TOKEN"] = _effective_token(account)
        return account, DirectTransport(), ""
    if not account["profile_id"]:  # dolphin mode
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' is in "
                          "dolphin mode but has no profile_id — set the Anty "
                          "profile id (dolphin_ensure_account_profile, "
                          "namespace=pinterest)")
    if not (account["access_token"] or account["refresh_token"]
            or _cached_row(account["key"])[0]):
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' has no "
                          "token material — access_token or refresh_token "
                          "(with client credentials) is required")
    globals()["_ACTIVE_TOKEN"] = _effective_token(account)
    return account, DolphinTransport(account), ""


def _disconnect() -> None:
    """disconnect(): HTTP is stateless — just drop the cached token."""
    globals()["_ACTIVE_TOKEN"] = ""


def _budget_ok(kind: str, account_key: str, max_per_period: int,
               period_s: int) -> bool:
    """Sliding-window budget counter; False when this period is spent."""
    if CTX is None:
        return True
    bucket = str(int(time.time() // period_s))
    with _token_db() as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS budgets("
                    " key TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                    " PRIMARY KEY(key, bucket))")
        row = con.execute("SELECT count FROM budgets WHERE key=? AND bucket=?",
                          [f"{kind}:{account_key}", bucket]).fetchone()
        if int(row[0] if row else 0) >= max_per_period:
            return False
        con.execute("INSERT INTO budgets(key, bucket, count) VALUES(?,?,1) "
                    "ON CONFLICT(key, bucket) DO UPDATE SET count=count+1",
                    [f"{kind}:{account_key}", bucket])
    return True


def _write_guards_ok(account_key: str) -> tuple[bool, str]:
    """The two spec guards on state-changing calls (pin_per_hour /
    pin_daily) — no official number is public, tips say tune to tier."""
    for kind, cfg_key, cap, period, unit in (
            ("pin_hour", "pin_per_hour", DEFAULT_PER_HOUR, 3600, "/hour"),
            ("pin_day", "pin_daily", DEFAULT_DAILY, 86400, "/day")):
        limit = _int_cfg(cfg_key, cap)
        if not _budget_ok(kind, account_key, limit, period):
            return False, (f"RATE_BUDGET_EXCEEDED: state-changing calls for "
                           f"account '{account_key}' hit the local cap of "
                           f"{limit}{unit} — the connector stops you BEFORE "
                           f"Pinterest does; tune {cfg_key} to your app's "
                           "limits in the developer portal")
    return True, ""


def _parse_api(resp: dict) -> dict:
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "text": str(resp.get("text") or ""), "error": "",
           "rate_limited": False, "token_invalid": False}
    if resp.get("error") and not out["status"]:
        out["error"] = _scrub(resp["error"])
        return out
    if out["text"]:
        try:
            out["data"] = json.loads(out["text"])
        except ValueError:
            out["data"] = None
    if out["ok"]:
        return out
    body = out["data"] if isinstance(out["data"], dict) else {}
    if out["status"] == 429:
        out["rate_limited"] = True
        out["error"] = _scrub("Pinterest rate limit hit (HTTP 429): "
                              f"{out['text'][:160]}")
    elif out["status"] in (401, 403):
        out["token_invalid"] = out["status"] == 401
        out["error"] = _scrub(f"Pinterest refused the call (HTTP "
                              f"{out['status']}, code {body.get('code') or '?'}):"
                              f" {body.get('message') or out['text'][:200]}")
    else:
        out["error"] = _scrub("Pinterest API error (HTTP "
                              f"{out['status']}): {out['text'][:200]}")
    return out


def _api(transport, account: dict, method: str, path: str, *, query=None,
         json_body=None) -> dict:
    """execute(): one API call with the automatic token-refresh ladder —
    an expired access token triggers ONE refresh + retry. READS back off
    exponentially on rate limits; WRITES never auto-retry (a blind
    publish retry would double-pin)."""
    method = method.upper()
    attempt = 0
    refreshed = False
    while True:
        parsed = _parse_api(transport.api_call(
            method, path, query=query, json_body=json_body))
        if parsed["token_invalid"] and not refreshed:
            refreshed = True
            res = _refresh_token(account, _cached_row(account["key"])[2]
                                 or account["refresh_token"])
            if res.get("ok"):
                globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
                continue
            parsed["error"] = ("TOKEN_REFRESH_FAILED: "
                               f"{_scrub(res.get('error', ''))} — the "
                               "access token is expired and the refresh "
                               "token refused to mint a new one")
            return parsed
        if not parsed["rate_limited"]:
            return parsed
        attempt += 1
        if method != "GET" or attempt > len(BACKOFF_S):
            return parsed
        delay = BACKOFF_S[attempt - 1]
        CTX.log("warn", f"Pinterest rate limit — GET {str(path)[:50]} retry "
                        f"{attempt}/{len(BACKOFF_S)} in {delay:.0f}s")
        time.sleep(delay)


def _media_source(params: dict, transport, account: dict) -> tuple[dict, str]:
    """Resolve the ONE image source: image_url = PULL; image_path /
    image_base64 = binary bridge POST (dolphin ONLY, else refused)."""
    image_url = str(params.get("image_url") or "").strip()
    raw_path = str(params.get("image_path") or "").strip()
    b64 = str(params.get("image_base64") or "").strip()
    if image_url and (raw_path or b64):
        return {}, ("BAD_CONFIG: give exactly ONE image source — "
                    "image_url (public PULL) or image_path/image_base64 "
                    "(binary route)")
    if image_url:
        return {"source_type": "image_url", "url": image_url}, ""
    if b64:
        try:
            size = len(base64.b64decode(b64, validate=False))
        except Exception:  # noqa: BLE001 — binascii errors included
            return {}, "BAD_CONFIG: image_base64 is not valid base64"
    elif raw_path:
        clean = raw_path.replace("\\", "/").lstrip("/")
        if ".." in clean.split("/"):
            return {}, "BAD_CONFIG: image_path must stay inside the fs jail"
        try:
            with open(os.path.join(CTX.data_path(""), clean), "rb") as fh:
                blob = fh.read()
            b64, size = base64.b64encode(blob).decode(), len(blob)
        except OSError as exc:
            return {}, (f"BAD_CONFIG: image_path '{clean}' not readable: "
                        f"{exc.strerror or 'os error'}")
    else:
        return {}, ("BAD_CONFIG: one image source is required — image_url, "
                    "image_path (fs jail) or image_base64")
    if size > MAX_IMAGE_BYTES:
        return {}, (f"BAD_CONFIG: image is {size} bytes — the binary route "
                    f"caps at {MAX_IMAGE_BYTES} bytes")
    if transport.kind != "dolphin":
        _journal("image_source_refused", account=account["key"])
        _emit("custom.pinterest.refused",
              {"code": "IMAGE_SOURCE_REQUIRES_BRIDGE",
               "account": account["key"]})
        return {}, ("IMAGE_SOURCE_REQUIRES_BRIDGE: binary pin images "
                    "(image_path/image_base64) need the local bridge "
                    "sidecar — the kernel transport carries text only. "
                    f"Start it on the Dolphin Anty host: {_BRIDGE_START}")
    return {"source_type": "image_base64", "data": b64}, ""


def _op_create(params: dict, run_ctx: dict, account: dict,
               transport) -> tuple[bool, str]:
    board_id = str(params.get("board_id") or "").strip()
    if not board_id:
        return False, "BAD_CONFIG: board_id is required"
    ok, err = _write_guards_ok(account["key"])
    if not ok:
        return False, err
    media_source, err = _media_source(params, transport, account)
    if err:
        return False, err
    body = {"board_id": board_id, "media_source": media_source}
    for key in ("title", "description"):
        if _txt(params, key, run_ctx):
            body[key] = _txt(params, key, run_ctx)
    if str(params.get("link") or "").strip():
        body["link"] = str(params.get("link")).strip()
    binary = transport.kind == "dolphin" and \
        media_source.get("source_type") == "image_base64"
    parsed = transport.pin_image(media_source, body) if binary else \
        _api(transport, account, "POST", "v5/pins", json_body=body)
    if not parsed["ok"] and binary and parsed.get("token_invalid"):
        res = _refresh_token(account, _cached_row(account["key"])[2]
                             or account["refresh_token"])
        if res.get("ok"):
            globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
            parsed = transport.pin_image(media_source, body)
        else:
            parsed["error"] = ("TOKEN_REFRESH_FAILED: "
                               f"{_scrub(res.get('error', ''))}")
    if not parsed["ok"]:
        return False, parsed["error"]
    data = parsed.get("data") or {}
    pin_id = str(data.get("id") or "").strip()
    if not pin_id:
        return False, _scrub("Pinterest answered without a pin id: "
                             f"{parsed['text'][:160]}")
    _set_vars(run_ctx, {"post": {"pin_id": pin_id, "board_id": board_id,
                                 "account": account["key"],
                                 "media_source": str(media_source.get("source_type")),
                                 "link": str(data.get("link") or params.get("link") or ""),
                                 "created_at": str(data.get("created_at") or "")}})
    _journal("pin_created", account=account["key"], pin_id=pin_id[:64],
             board_id=board_id[:64])
    _audit("pin.create", account=account["key"], pin_id=pin_id[:64],
           board_id=board_id[:64])
    _emit("custom.pinterest.post", {"account": account["key"],
                                    "pin_id": pin_id[:64],
                                    "board_id": board_id[:64],
                                    "media_source":
                                        str(media_source.get("source_type"))})
    return True, f"pin created on account {account['key']}: {pin_id}"


def _op_delete(params: dict, run_ctx: dict, account: dict,
               transport) -> tuple[bool, str]:
    pin_id = str(params.get("pin_id") or "").strip()
    if not pin_id:
        return False, "BAD_CONFIG: pin_id is required"
    ok, err = _write_guards_ok(account["key"])
    if not ok:
        return False, err
    parsed = _api(transport, account, "DELETE", f"v5/pins/{pin_id}")
    if not parsed["ok"]:
        return False, parsed["error"]
    _journal("pin_deleted", account=account["key"], pin_id=pin_id[:64])
    _audit("pin.delete", account=account["key"], pin_id=pin_id[:64])
    return True, f"pin {pin_id[:40]} deleted"


def _op_read(params: dict, run_ctx: dict, account: dict,
             transport) -> tuple[bool, str]:
    pin_id = str(params.get("pin_id") or "").strip()
    if not pin_id:
        return False, "BAD_CONFIG: pin_id is required"
    parsed = _api(transport, account, "GET", f"v5/pins/{pin_id}",
                  query={"fields": str(params.get("fields")
                                       or PIN_FIELDS).strip()})
    if not parsed["ok"]:
        return False, parsed["error"]
    data = parsed.get("data") or {}
    _set_vars(run_ctx, {"pin": data})
    return True, f"pin {pin_id[:40]}: {str(data.get('title') or '(untitled)')[:60]}"


def _op_board_create(params: dict, run_ctx: dict, account: dict,
                     transport) -> tuple[bool, str]:
    name = _txt(params, "name", run_ctx)
    if not name:
        return False, "BAD_CONFIG: name is required"
    ok, err = _write_guards_ok(account["key"])
    if not ok:
        return False, err
    body = {"name": name}
    if str(params.get("description") or "").strip():
        body["description"] = str(params.get("description")).strip()
    privacy = str(params.get("privacy") or "").strip().lower()
    if privacy in ("public", "protected", "secret"):
        body["privacy"] = privacy.upper()
    parsed = _api(transport, account, "POST", "v5/boards", json_body=body)
    if not parsed["ok"]:
        return False, parsed["error"]
    data = parsed.get("data") or {}
    _set_vars(run_ctx, {"board": data})
    board_id = str(data.get("id") or "")[:64]
    _journal("board_created", account=account["key"], board_id=board_id)
    _audit("board.create", account=account["key"], board_id=board_id,
           name=name[:120])
    return True, f"board '{name[:60]}' created: {data.get('id') or '?'}"


def _boards_page(op: str, params: dict, run_ctx: dict, account: dict,
                 transport) -> tuple[bool, str]:
    """Shared reader for boards and board pins (page_size/bookmark)."""
    if op == "list":
        path, fields, vars_key, board_id = "v5/boards", BOARD_FIELDS, "boards", ""
    else:
        board_id = str(params.get("board_id") or "").strip()
        if not board_id:
            return False, "BAD_CONFIG: board_id is required"
        path, fields, vars_key = (f"v5/boards/{board_id}/pins", PIN_FIELDS,
                                  "board_pins")
    try:
        page_size = max(1, min(100, int(float(params.get("page_size") or 25))))
    except (TypeError, ValueError):
        page_size = 25
    query = {"page_size": page_size, "fields":
             str(params.get("fields") or fields).strip()}
    if str(params.get("bookmark") or "").strip():
        query["bookmark"] = str(params.get("bookmark")).strip()
    parsed = _api(transport, account, "GET", path, query=query)
    if not parsed["ok"]:
        return False, parsed["error"]
    data = parsed.get("data") or {}
    rows = data.get("items") or data.get("data") or []
    if not isinstance(rows, list):
        rows = []
    payload = {vars_key: rows, "bookmark": str(data.get("bookmark") or "")}
    if op != "list":
        payload["board_id"] = board_id
    _set_vars(run_ctx, payload)
    if op == "list":
        names = ", ".join(str((b or {}).get("name") or "")[:24]
                          for b in rows[:6])
        tail = (f" — next bookmark {str(data.get('bookmark'))[:24]}"
                if data.get("bookmark") else "")
        return True, f"{len(rows)} board(s)" + (f": {names}" if names else "") \
            + tail
    return True, f"{len(rows)} pin(s) on board {board_id[:40]}"


_op_board_list = functools.partial(_boards_page, "list")
_op_board_pins = functools.partial(_boards_page, "pins")


def _op_analytics(params: dict, run_ctx: dict, account: dict,
                  transport) -> tuple[bool, str]:
    """Pin metrics; a 403 surfaces ACCESS_DENIED verbatim."""
    pin_id = str(params.get("pin_id") or "").strip()
    if not pin_id:
        return False, "BAD_CONFIG: pin_id is required"
    end_date = str(params.get("end_date") or time.strftime(
        "%Y-%m-%d", time.gmtime(time.time() - 86400))).strip()
    try:
        days = max(1, min(90, int(float(params.get("days")
                                         or ANALYTICS_DAYS_DEFAULT))))
    except (TypeError, ValueError):
        days = ANALYTICS_DAYS_DEFAULT
    try:  # end_date -> epoch for the start_date window
        epoch = time.mktime(time.strptime(end_date, "%Y-%m-%d"))
    except ValueError:
        epoch = time.time()
    start_date = str(params.get("start_date") or time.strftime(
        "%Y-%m-%d", time.gmtime(max(0, epoch - days * 86400))))
    query = {"start_date": start_date, "end_date": end_date,
             "metric_types": str(params.get("metric_types")
                                 or ANALYTICS_METRICS_DEFAULT).strip(),
             "app_types": str(params.get("app_types") or "ALL").strip(),
             "split_field": str(params.get("split_field") or "NO_SPLIT")}
    parsed = _api(transport, account, "GET", f"v5/pins/{pin_id}/analytics",
                  query=query)
    if not parsed["ok"]:
        if parsed["status"] == 403:
            return False, ("ACCESS_DENIED: no Pinterest analytics scope "
                           f"on this app — server said: {parsed['text'][:240]}")
        return False, parsed["error"]
    data = parsed.get("data") or {}
    _set_vars(run_ctx, {"analytics": {"pin_id": pin_id, "start_date":
                                      start_date, "end_date": end_date,
                                      "totals": data}})
    return True, f"pin analytics {start_date}..{end_date} ({len(data)} groups)"


def _op_account_read(params: dict, run_ctx: dict, account: dict,
                     transport) -> tuple[bool, str]:
    fields = ("username,account_name,website_url,follower_count,"
              "following_count,pin_count,monthly_views")
    parsed = _api(transport, account, "GET", "v5/user_account",
                  query={"fields": str(params.get("fields") or fields).strip()})
    if not parsed["ok"]:
        if parsed["status"] == 403:
            return False, ("ACCESS_DENIED: no user_account.read scope — "
                           f"server said: {parsed['text'][:240]}")
        return False, parsed["error"]
    data = parsed.get("data") or {}
    _set_vars(run_ctx, {"profile": data})
    return True, (f"account @{data.get('username', '?')}: "
                  f"{data.get('follower_count', '?')} followers, "
                  f"{data.get('pin_count', '?')} pins, monthly views "
                  f"{data.get('monthly_views', '?')}")


def _op_refresh_token(params, run_ctx, account, transport):
    res = _refresh_token(account, _cached_row(account["key"])[2]
                         or account["refresh_token"])
    if not res.get("ok"):
        return False, res.get("error", "refresh failed")
    globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
    ttl_h = round(int(res.get("expires_in", DEFAULT_TOKEN_TTL_S)) / 3600)
    return True, (f"access token refreshed for account '{account['key']}' "
                  f"(~{ttl_h}h); cached in the fs jail; "
                  f"token_expires_at={_expiry_iso(account['key']) or 'unknown'}")


def _expiry_iso(account_key: str) -> str:
    exp = _cached_row(account_key)[1]
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp)) if exp else ""


def action_pin_accounts(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `pin_accounts`: pool status — flags only, no tokens."""
    if CTX is None:
        return False, "plugin context is not initialized"
    err, pool = _accounts()
    if err:
        return False, err
    state = _direct_limit_state(pool)
    bridge_ok = None  # unknown until a dolphin account asks
    rows = []
    for acc in pool.values():
        cached = _cached_row(acc["key"])
        row = {"account": acc["key"], "mode": acc["connection_mode"],
               "token": bool(acc["access_token"]) or bool(cached[0]),
               "refresh": bool(acc["refresh_token"]) or bool(cached[2]),
               "client_id": acc["client_id"], "user_id": acc["user_id"],
               "token_expires_at": _expiry_iso(acc["key"]) or "unknown",
               "profile_id": acc["profile_id"]}
        if acc["connection_mode"] == "dolphin":
            if bridge_ok is None:
                probe = _http("GET", f"{_bridge_url()}/health")
                bridge_ok = bool(probe.get("ok")) or bool(probe.get("status"))
            row["bridge"] = "up" if bridge_ok else "DOWN"
        rows.append(row)
    stamps = [e for e in (_cached_row(a["key"])[1] for a in pool.values())
              if e > 0]
    expiry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(min(stamps))) \
        if stamps else "unknown"
    _set_vars(run_ctx, {"accounts": rows, "token_expires_at": expiry,
                        "direct": {k: state[k] for k in
                                   ("count", "limit", "policy", "over_limit")}})
    summary = (f"{len(rows)} account(s); direct {state['count']}/"
               f"{state['limit']} (policy {state['policy']}"
               + (", OVER LIMIT" if state["over_limit"] else "")
               + f"); token_expires_at={expiry}")
    lines = [f"- {r['account']}: mode={r['mode']}"
             + ("" if r["mode"] == "direct" else
                f", profile={r['profile_id'] or 'MISSING'}"
                + (f", bridge={r.get('bridge')}" if "bridge" in r else ""))
             + f", token={'yes' if r['token'] else 'NO'}"
             + f", refresh={'yes' if r['refresh'] else 'NO'}"
             + f", client_id={r['client_id'] or '-'}"
             + f", user_id={r['user_id'] or '-'}"
             + f", token_expires_at={r['token_expires_at']}"
             for r in rows]
    _journal("accounts_card", count=len(rows))
    return True, summary + "\n" + "\n".join(lines)


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    err, pool = _accounts()
    state = _direct_limit_state(pool) if pool else {}
    dolphins = sum(1 for a in pool.values() if a["connection_mode"] == "dolphin")
    ctx.log("info", "pinterest-connector loaded — Pinterest v5 API, "
                    f"{len(pool)} account(s)"
                    + (f" ({dolphins} dolphin)" if pool else "")
                    + ("; direct-mode limit "
                       f"{state.get('limit')}/{state.get('count')} (policy "
                       f"{state.get('policy')})" if pool else "")
                    + ("" if not err else f"; {err}"))


def on_unload(ctx) -> None:
    _disconnect()
    ctx.log("info", "pinterest-connector unloaded — cached token dropped")


def _dispatch(op, params: dict, run_ctx: dict) -> tuple[bool, str]:
    """connect() -> execute() -> disconnect(); fail-closed without ctx."""
    if CTX is None:
        return False, "plugin context is not initialized"
    account, transport, err = _connect(params)
    if err:
        return False, _scrub(err)
    try:
        return op(params, run_ctx, account, transport)
    finally:
        _disconnect()


def action_pin_create(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_create`: {account?, board_id, image_url|image_path|
    image_base64, title?, description?, link?} — guarded, audited."""
    return _dispatch(_op_create, params, run_ctx)


def action_pin_delete(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_delete`: {pin_id, account?} — guarded, audited."""
    return _dispatch(_op_delete, params, run_ctx)


def action_pin_read(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_read`: {pin_id, fields?, account?} -> {pin.pin}."""
    return _dispatch(_op_read, params, run_ctx)


def action_pin_board_create(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_board_create`: {name, description?, privacy?, account?}."""
    return _dispatch(_op_board_create, params, run_ctx)


def action_pin_board_list(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_board_list`: {page_size?, bookmark?, fields?, account?}."""
    return _dispatch(_op_board_list, params, run_ctx)


def action_pin_board_pins(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_board_pins`: {board_id, page_size?, bookmark?, fields?,
    account?} -> {pin.board_pins}."""
    return _dispatch(_op_board_pins, params, run_ctx)


def action_pin_analytics(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_analytics`: {pin_id, metric_types?, start_date?, end_date?,
    days?, account?} -> {pin.analytics}; 403 -> ACCESS_DENIED verbatim."""
    return _dispatch(_op_analytics, params, run_ctx)


def action_pin_account_read(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_account_read`: {fields?, account?} -> {pin.profile}."""
    return _dispatch(_op_account_read, params, run_ctx)


def action_pin_refresh_token(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`pin_refresh_token`: {account?} — force a refresh now."""
    return _dispatch(_op_refresh_token, params, run_ctx)


CTX = None
