# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — linkedin-connector: LinkedIn via the official versioned
REST API with a per-account transport switch (Plugin API 1.4).

Modes are chosen PER ACCOUNT in the `li_accounts_json` secret — never
globally: `direct` is plain HTTPS to api.linkedin.com through ctx.http
(bearer token + pinned LinkedIn-Version header; one trusted account —
pools belong in dolphin); `dolphin` routes the same operations through
the local bridge sidecar, which performs the call THROUGH THAT PROFILE'S
PROXY (IP consistency), carries the registerUpload + binary PUT image
seam the kernel transport cannot, and can drive linkedin.com pages over
CDP. Both transports implement the same connect / execute / disconnect
seam — callers never learn which mode is in play.

Token lifecycle: member access tokens live 60 days, refresh tokens 365
days; the fs-jail cache tracks the absolute expiry (`token_expires_at`
feeds connector-guard horizon alerts), auto-refreshes inside the margin
and retries ONCE after a forced refresh on a 401; `li_refresh_token`
forces one on demand. Guards are CONFIGURABLE, not invented (the real
ceiling is the app's approved product); WRITES never auto-retry on
throttles. li_metrics surfaces a denied product as ACCESS_DENIED
verbatim — no fake zeros; image posts ride the bridge's registerUpload
+ binary PUT (direct refuses IMAGE_UPLOAD_REQUIRES_BRIDGE). Webhooks
are verified fail-closed against the account app_secret
(X-LinkedIn-Signature = HMAC-SHA256 of the raw body), parsed into
canonical AgentEvents (unknown never crashes) and routed into REAL
kernel tasks via li_tasks_json. Tokens live only in the Fernet-encrypted
secret plus the fs-jail refresh cache, scrubbed from every output.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
from contextlib import closing
from functools import partial

CTX = None
API_HOST = "api.linkedin.com"
OAUTH_PATH, RESTLI_PROTOCOL = "oauth/v2/accessToken", "2.0.0"
DEFAULT_VERSION, DEFAULT_BRIDGE_URL = "202406", "http://127.0.0.1:8086"
_BRIDGE_START = ("cd plugins/linkedin-connector/bridge && python main.py " "serve --host 127.0.0.1 --port 8086")
EVENTS_JOURNAL, AUDIT_FILE = "events.jsonl", "audit.jsonl"
AUDIT_STAMP = "tarelgo:linkedin-connector:v1"
STATE_DB = "state.db"
JOURNAL_LINE_CAP, JOURNAL_MAX_LINES, JOURNAL_TRIM_TO = 3000, 4000, 2500
AUDIT_LINE_CAP = 4000
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)     # exponential ladder, READS only
MAX_ACCOUNTS = 50
DEFAULT_POST_PER_DAY, DEFAULT_COMMENT_PER_HOUR, DEFAULT_MAX_PER_HOUR = 25, 20, 60
DEDUPE_H = 1                         # identical-body webhook window (hours)
TOKEN_MARGIN_S = 6 * 3600            # auto-refresh 6 h before expiry
DEFAULT_TOKEN_TTL_S, DEFAULT_REFRESH_TTL_S = 60 * 86400, 365 * 86400
MAX_IMAGE_BYTES, MAX_COMMENTARY_CHARS = 10 * 1024 * 1024, 3000
WEBHOOK_EVENTS_CAP, DEDUPE_ROWS_CAP = 50, 5000
ACC_FIELDS = ("access_token", "refresh_token", "client_id", "client_secret",
              "member_urn", "profile_id", "app_secret")
SCRUB_FIELDS = ("access_token", "refresh_token", "client_secret", "app_secret")
ACTIVITY_TYPES = {"COMMENT": "comment.created", "REACTION": "reaction.created",
                  "SHARE": "post.created", "POST": "post.created"}
_SQL_TOKENS = ("CREATE TABLE IF NOT EXISTS tokens(" " key TEXT PRIMARY KEY, token TEXT, expires REAL,"
               " refresh TEXT DEFAULT '', refresh_expires REAL DEFAULT 0)")
RATE_LOCK = threading.Lock()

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
    base = _cfg("li_bridge_url", DEFAULT_BRIDGE_URL).rstrip("/")
    return base if base.startswith(("http://", "https://")) else "http://" + base

def _version() -> str:
    """LinkedIn-Version header value — 6 digits (YYYYMM) or the default."""
    val = _cfg("li_version", DEFAULT_VERSION).strip()
    return val if re.fullmatch(r"\d{6}", val) else DEFAULT_VERSION

def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — production goes through ctx.http (host
    allowlist enforced by the kernel); tests patch this."""
    return CTX.http(method, url, headers=headers or {}, body=body, timeout=15.0)

def _txt(params: dict, key: str, run_ctx: dict) -> str:
    """Param text with the {text} draft-substitution convention."""
    return str(params.get(key) or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()

def _urn_quote(urn: str) -> str:
    """A LinkedIn URN (urn:li:share:...) inside a URL path segment."""
    return urllib.parse.quote(str(urn or "").strip(), safe="")

def _lim(params: dict, key: str, default: int, cap: int) -> int:
    try:
        return max(1, min(cap, int(params.get(key) or default)))
    except (TypeError, ValueError):
        return default

def _token_db():
    return closing(sqlite3.connect(CTX.data_path(STATE_DB), timeout=15))

def _tokens() -> list:
    """Every credential that must never appear in an output string."""
    out = []
    for acc in (_accounts()[1] or {}).values():
        out.extend(str(acc[k]) for k in SCRUB_FIELDS if acc.get(k))
    if _secret("li_bridge_token"):
        out.append(_secret("li_bridge_token"))
    if CTX is not None:
        try:
            with _token_db() as con, con:
                con.execute(_SQL_TOKENS)
                rows = con.execute("SELECT token, refresh FROM tokens").fetchall() or []
                out.extend(str(v) for r in rows for v in r if v)
        except Exception:  # noqa: BLE001 — scrubbing is best-effort
            pass
    return out

def _scrub(text) -> str:
    out = str(text)
    for tok in _tokens():
        if tok:
            out = out.replace(tok, "***")
    return out[:400]

def _set_vars(run_ctx: dict, data: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["li"] = dict(data)
    except Exception:  # noqa: BLE001 — vars are sugar, never the path
        pass

def _accounts() -> tuple:
    """(error, pool) — li_accounts_json: {key: {connection_mode,
    access_token, refresh_token, client_id, client_secret, member_urn,
    profile_id, app_secret}}."""
    raw = _secret("li_accounts_json")
    if not raw:
        return ("BAD_CONFIG: no li_accounts_json secret — fill the account pool "
                "on the Plugins page (see the plugin README)", {})
    try:
        data = json.loads(raw)
    except ValueError:
        return ("BAD_CONFIG: li_accounts_json is not valid JSON", {})
    if not isinstance(data, dict) or not data:
        return ("BAD_CONFIG: li_accounts_json must be a non-empty object of " "account entries", {})
    pool = {}
    for key, val in list(data.items())[:MAX_ACCOUNTS]:
        if not isinstance(val, dict):
            continue
        mode = str(val.get("connection_mode") or "direct").strip().lower()
        acc = {"key": str(key)[:64], "connection_mode": mode if mode in ("direct", "dolphin") else "direct"}
        for field in ACC_FIELDS:
            acc[field] = str(val.get(field) or "").strip()
        pool[acc["key"]] = acc
    if not pool:
        return ("BAD_CONFIG: li_accounts_json has no valid account entries", {})
    return "", pool

def _direct_limit_state(pool: dict) -> dict:
    """Keeps 'direct' for ONE trusted account; pools belong in dolphin."""
    count = sum(1 for a in pool.values() if a["connection_mode"] == "direct")
    policy = _cfg("li_direct_mode_policy", "refuse").strip().lower()
    policy = policy if policy in ("refuse", "warn") else "refuse"
    limit = _int_cfg("li_direct_accounts_limit", 1, 1, 1000)
    return {"count": count, "limit": limit, "policy": policy, "over_limit": count > limit}

def _cached_row(account_key: str) -> tuple:
    """(token, expires, refresh, refresh_expires) from the fs-jail cache, or empty."""
    if CTX is None:
        return "", 0.0, "", 0.0
    try:
        with _token_db() as con, con:
            con.execute(_SQL_TOKENS)
            row = con.execute("SELECT token, expires, refresh, refresh_expires" " FROM tokens WHERE key=?",
                              ["li:" + account_key]).fetchone()
            if row:
                return (str(row[0] or ""), float(row[1] or 0), str(row[2] or ""), float(row[3] or 0))
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass
    return "", 0.0, "", 0.0

def _store_cached_token(account_key: str, token: str, ttl_s: float, refresh: str, refresh_ttl_s: float) -> None:
    if CTX is None or not token:
        return
    try:
        with _token_db() as con, con:
            con.execute(_SQL_TOKENS)
            con.execute("INSERT INTO tokens(key, token, expires, refresh, "
                        "refresh_expires) VALUES(?,?,?,?,?) ON CONFLICT(key) DO "
                        "UPDATE SET token=excluded.token, expires=excluded.expires,"
                        " refresh=COALESCE(NULLIF(excluded.refresh,''),"
                        "tokens.refresh), refresh_expires=excluded.refresh_expires",
                        ["li:" + account_key, token, time.time() + max(60.0, ttl_s),
                         refresh, time.time() + max(60.0, refresh_ttl_s)])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass

def _expiry_iso(account_key: str) -> str:
    exp = _cached_row(account_key)[1]
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp)) if exp else ""

def _effective_token(account: dict) -> str:
    """Freshest member token: fs-jail cache (auto-refreshed in the margin) or secret."""
    cached, expires, refresh, _re = _cached_row(account["key"])
    if cached and expires and expires <= time.time() + TOKEN_MARGIN_S:
        res = _refresh_token(account, refresh or account["refresh_token"])
        if res.get("ok"):
            return str(res["access_token"])
        CTX.log("warn", f"proactive refresh failed for '{account['key']}'")
    return cached or account["access_token"]

def _refresh_token(account: dict, refresh_token: str) -> dict:
    """refresh_token grant at /oauth/v2/accessToken (60-day member token,
    365-day refresh token). Returns {ok, error?, access_token?} — never raises."""
    if not (account["client_id"] and account["client_secret"] and refresh_token):
        what = ("client_id/client_secret" if not (account["client_id"] and account["client_secret"])
                else "refresh_token — paste one from the 3-legged OAuth flow")
        return {"ok": False, "error": "BAD_CONFIG: account '%s' has no %s — the"
                " refresh grant needs it" % (account["key"], what)}
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": account["client_id"], "client_secret": account["client_secret"]}
    resp = _http("POST", f"https://{API_HOST}/{OAUTH_PATH}", headers={
        "Content-Type": "application/x-www-form-urlencoded"}, body=urllib.parse.urlencode(form))
    try:
        data = json.loads(resp.get("text") or "{}")
    except ValueError:
        data = {}
    if not resp.get("ok"):
        msg = (data.get("error_description") or data.get("error") or resp.get("text") or "")[:200]
        return {"ok": False, "error": _scrub("LinkedIn token endpoint refused the "
                "refresh (HTTP %s): %s" % (resp.get("status") or "?", msg))}
    token = str(data.get("access_token") or "").strip()
    if not token:
        return {"ok": False, "error": "token endpoint answered without an access_token"}
    ttl = float(data.get("expires_in") or DEFAULT_TOKEN_TTL_S)
    _store_cached_token(account["key"], token, ttl, str(data.get("refresh_token") or refresh_token),
                        float(data.get("refresh_token_expires_in") or DEFAULT_REFRESH_TTL_S))
    _audit("token.refreshed", account=account["key"], ttl_days=round(ttl / 86400, 1),
           token_expires_at=_expiry_iso(account["key"]))
    return {"ok": True, "access_token": token, "expires_in": ttl}

def _journal(note: str, **fields) -> None:
    if CTX is None:
        return
    try:
        path = CTX.data_path(EVENTS_JOURNAL)
        line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "note": note}
        line.update(fields)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")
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
    """One audit.jsonl line per state-changing op (house rule 9)."""
    if CTX is None:
        return
    try:
        record = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "origin": "tarelgo",
                  "plugin": "linkedin-connector", "stamp": AUDIT_STAMP, "event": note}
        record.update(fields)
        with open(CTX.data_path(AUDIT_FILE), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False)[:AUDIT_LINE_CAP] + "\n")
    except Exception:  # noqa: BLE001 — audit degrades to the journal
        pass

def _emit(event: str, data: dict) -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit(event, data)
    except Exception:  # noqa: BLE001 — event bus is API 2.0+
        pass
    CTX.log("info", f"{event}: {json.dumps(data, ensure_ascii=False)[:160]}")

def _refuse(code: str, account: str) -> None:
    """Journal + bell for every structured refusal a tree can branch on."""
    _journal("refused", code=code, account=account)
    _emit("custom.linkedin.refused", {"code": code, "account": account})

def _bridge_resp(resp: dict) -> dict:
    """Normalize one bridge sidecar answer into the transport shape."""
    if resp.get("error") and not resp.get("status"):
        return {"ok": False, "status": 0, "data": None, "text": "", "linkedin_id": "",
                "error": "DOLPHIN_UNAVAILABLE: the LinkedIn bridge sidecar is not "
                f"reachable at {_bridge_url()} — start it on the Dolphin Anty host: "
                f"{_BRIDGE_START} (see the plugin README)"}
    try:
        data = json.loads(resp.get("text") or "{}")
    except ValueError:
        data = {}
    if int(resp.get("status") or 0) == 401 or (data or {}).get("code") == "BRIDGE_AUTH":
        return {"ok": False, "status": resp.get("status"), "data": None, "text": "",
                "linkedin_id": "", "error": "DOLPHIN_UNAVAILABLE: bridge rejected the "
                "X-Bridge-Token (same token in the li_bridge_token secret and the " "TARELGO_BRIDGE_TOKEN env)"}
    return {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
            "data": data, "text": str(resp.get("text") or ""), "error": "",
            "linkedin_id": str((data or {}).get("linkedin_id") or "")}

class DirectTransport:
    """api.linkedin.com through ctx.http; bearer + pinned version on /rest/."""

    kind = "direct"

    def api_call(self, method: str, path: str, *, query=None, json_body=None) -> dict:
        url = f"https://{API_HOST}/{str(path).lstrip('/')}"
        params = dict(query or {})
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {_current_token()}"}
        if url.startswith(f"https://{API_HOST}/rest/"):
            headers["LinkedIn-Version"] = _version()
            headers["X-Restli-Protocol-Version"] = RESTLI_PROTOCOL
        body = None
        if json_body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(json_body, ensure_ascii=False)
        return _http(method.upper(), url, headers=headers, body=body)

class DolphinTransport:
    """api.linkedin.com THROUGH the Dolphin profile proxy + the binary image
    seam — the loopback bridge does both (proxy resolved at call time)."""

    kind = "dolphin"

    def __init__(self, account: dict):
        self.account = account

    def _bridge_post(self, endpoint: str, payload: dict) -> dict:
        headers = {"Content-Type": "application/json"}
        token = _secret("li_bridge_token")
        if token:
            headers["X-Bridge-Token"] = token
        return _http("POST", f"{_bridge_url()}{endpoint}", headers=headers, body=json.dumps(payload, ensure_ascii=False))

    def api_call(self, method: str, path: str, *, query=None, json_body=None) -> dict:
        resp = self._bridge_post("/api", {
            "method": method.upper(), "path": str(path).lstrip("/"),
            "query": query or {}, "json_body": json_body, "version": _version(),
            "restli": RESTLI_PROTOCOL, "access_token": _current_token(),
            "profile_id": self.account.get("profile_id")})
        return _bridge_resp(resp)

    def register_image(self, source: dict, owner_urn: str, mime: str) -> dict:
        """registerUpload + binary PUT inside the bridge; {ok, image_urn?, error?}."""
        payload = {"profile_id": self.account.get("profile_id"),
                   "access_token": _current_token(), "version": _version(),
                   "restli": RESTLI_PROTOCOL, "owner_urn": owner_urn,
                   "mime": mime or "image/jpeg"}
        key = "image_url" if source.get("kind") == "image_url" else "content_base64"
        payload[key] = source.get("url") if key == "image_url" else source.get("data")
        return _bridge_resp(self._bridge_post("/image_upload", payload))

def _current_token() -> str:
    return globals().get("_ACTIVE_TOKEN", "")

def _connect(params: dict) -> tuple:
    """connect(): validate config, apply the direct-mode pool rule, select the
    transport by connection_mode. Returns (account, transport, error)."""
    err, pool = _accounts()
    if err:
        return {}, None, err
    asked = str(params.get("account") or "").strip()
    if asked and asked not in pool:
        return {}, None, (f"BAD_CONFIG: account '{asked[:40]}' is not in "
                          f"li_accounts_json — known: {', '.join(list(pool)[:10])}")
    account = pool[asked or next(iter(pool))]
    state = _direct_limit_state(pool)
    if account["connection_mode"] == "direct":
        if state["over_limit"] and state["policy"] == "refuse":
            _refuse("DIRECT_MODE_LIMIT", account["key"])
            return {}, None, (f"DIRECT_MODE_LIMIT: {state['count']} accounts run in "
                              f"direct mode (limit {state['limit']}) — mass work without "
                              "browser isolation gets accounts blocked; switch the pool "
                              "to connection_mode=dolphin or raise li_direct_accounts_limit")
        if not account["access_token"] and not _cached_row(account["key"])[0]:
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has no "
                              "access_token — a 3-legged OAuth member token is needed")
        if state["over_limit"]:
            CTX.log("warn", f"direct-mode over limit ({state['count']}/"
                            f"{state['limit']}) on '{account['key']}' — policy=warn")
        globals()["_ACTIVE_TOKEN"] = _effective_token(account)
        return account, DirectTransport(), ""
    if not account["profile_id"]:
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' is in dolphin mode "
                          "but has no profile_id — set the Dolphin Anty profile id " "(see the dolphin-connector plugin)")
    if not (account["access_token"] or account["refresh_token"]
            or _cached_row(account["key"])[0]):
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' has no token "
                          "material — access_token or refresh_token is required")
    globals()["_ACTIVE_TOKEN"] = _effective_token(account)
    return account, DolphinTransport(account), ""

def _disconnect() -> None:
    """disconnect(): HTTP is stateless — just drop the cached token."""
    globals()["_ACTIVE_TOKEN"] = ""

def _counter(table: str, key: str, bucket: str, max_count: int) -> bool:
    """One fs-jail counter row (state.db, SQLite WAL, thread lock); False at cap."""
    with RATE_LOCK, _token_db() as con, con:
        con.execute(f"CREATE TABLE IF NOT EXISTS {table}(" " key TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                    " PRIMARY KEY(key, bucket))")
        row = con.execute(f"SELECT count FROM {table} WHERE key=? AND bucket=?", [key, bucket]).fetchone()
        if int(row[0] if row else 0) >= max_count:
            return False
        con.execute(f"INSERT INTO {table}(key, bucket, count) VALUES(?,?,1) ON "
                    "CONFLICT(key, bucket) DO UPDATE SET count=count+1", [key, bucket])
    return True

def _budget_refused(account_key: str, cap_key: str, default: int) -> str:
    """The configurable local guard; '' when the call may proceed."""
    cap = _int_cfg(cap_key, default)
    kind = "post" if cap_key.endswith("per_day") else "comment"
    bucket = str(int(time.time() // 86400)) if kind == "post" else time.strftime("%Y%m%d%H")
    if _counter("budgets", f"{kind}:{account_key}", bucket, cap):
        return ""
    _refuse("RATE_BUDGET_EXCEEDED", account_key)
    return (f"RATE_BUDGET_EXCEEDED: the {cap_key} budget for account '{account_key}' "
            f"is spent ({cap_key}={cap}) — tune it to your app's approved product " "limits or wait for the window to reset")

def _parse_rest(resp: dict) -> dict:
    """Normalize one transport answer; classify 429 / 401 / 403."""
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "text": str(resp.get("text") or ""), "error": "",
           "rate_limited": False, "token_invalid": False, "denied": False,
           "linkedin_id": str(resp.get("linkedin_id") or "")}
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
    data = out["data"] if isinstance(out["data"], dict) else {}
    msg = str(data.get("message") or data.get("error_description") or data.get("error") or "")[:220] or out["text"][:200]
    flags = {429: "rate_limited", 401: "token_invalid", 403: "denied"}
    if out["status"] in flags:
        out[flags[out["status"]]] = True
    heads = {429: "LinkedIn rate limit hit (HTTP 429): ", 401: "LinkedIn rejected the access token (HTTP 401): ",
             403: "ACCESS_DENIED: the app's approved products do not include this " "endpoint — LinkedIn said: "}
    head = heads.get(out["status"], f"LinkedIn API error (HTTP {out['status']}): ")
    out["error"] = _scrub(head + msg)
    return out

def _rest(transport, account: dict, method: str, path: str, *, query=None, json_body=None) -> dict:
    """execute(): one versioned-REST call with the auto token-refresh ladder —
    a 401 triggers ONE forced refresh + retry (writes included: the request was
    never accepted). READS back off exponentially on 429; WRITES never retry."""
    method = method.upper()
    attempt, refreshed = 0, False
    while True:
        parsed = _parse_rest(transport.api_call(method, path, query=query, json_body=json_body))
        if parsed["token_invalid"] and not refreshed:
            refreshed = True
            row = _cached_row(account["key"])
            res = _refresh_token(account, row[2] or account["refresh_token"])
            if res.get("ok"):
                globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
                continue
            parsed["error"] = ("TOKEN_REFRESH_FAILED: " + _scrub(res.get("error", ""))
                               + " — the member token expired and the refresh token "
                               "refused to mint a new one; re-authorize the account")
            _refuse("TOKEN_REFRESH_FAILED", account["key"])
            return parsed
        if not parsed["rate_limited"]:
            return parsed
        attempt += 1
        if method != "GET" or attempt > len(BACKOFF_S):
            if method != "GET":
                parsed["error"] = ("WRITE_REFUSED_ON_RATE_LIMIT: "
                                   + parsed["error"][:300])
            return parsed  # writes never auto-retry (a retry double-posts)
        delay = BACKOFF_S[attempt - 1]
        CTX.log("warn", f"LinkedIn 429 — GET {str(path)[:50]} retry {attempt}/" f"{len(BACKOFF_S)} in {delay:.0f}s")
        time.sleep(delay)

def _media_source(params: dict, transport, account: dict) -> tuple:
    """Resolve the ONE image source for the bridge's registerUpload + binary PUT.
    Direct mode refuses — the kernel transport carries text only."""
    image_url = str(params.get("image_url") or "").strip()
    raw_path = str(params.get("image_path") or "").strip()
    b64 = str(params.get("image_base64") or "").strip()
    if not (image_url or raw_path or b64):
        return None, ""
    if image_url and (raw_path or b64):
        return None, "BAD_CONFIG: give exactly ONE image source (image_url, image_path, image_base64)"
    size = 0
    if b64:
        try:
            size = len(base64.b64decode(b64, validate=False))
        except Exception:  # noqa: BLE001 — binascii errors included
            return None, "BAD_CONFIG: image_base64 is not valid base64"
        kind, data = "image_b64", b64
    elif image_url:
        kind, data = "image_url", image_url
    else:
        clean = raw_path.replace("\\", "/").lstrip("/")
        if not clean or ".." in clean.split("/"):
            return None, "BAD_CONFIG: image_path must stay inside the fs jail"
        try:
            with open(os.path.join(CTX.data_path(""), clean), "rb") as fh:
                blob = fh.read()
            data = base64.b64encode(blob).decode()
            kind, size = "image_b64", len(blob)
        except OSError as exc:
            return None, f"BAD_CONFIG: image_path unreadable: {exc.strerror}"
    if size and size > MAX_IMAGE_BYTES:
        return None, f"BAD_CONFIG: image is {size} bytes — cap is {MAX_IMAGE_BYTES}"
    if transport.kind != "dolphin":
        _refuse("IMAGE_UPLOAD_REQUIRES_BRIDGE", account["key"])
        return None, ("IMAGE_UPLOAD_REQUIRES_BRIDGE: image posts need the bridge "
                      f"sidecar's registerUpload + binary PUT — start it: {_BRIDGE_START}")
    mime = str(params.get("image_mime") or "").strip().lower()
    return {"kind": kind, "url": data if kind == "image_url" else "",
            "data": data if kind == "image_b64" else "",
            "mime": mime if mime.startswith("image/") else "image/jpeg"}, ""

def _local_name(field) -> str:
    """firstName/lastName localized objects -> one display string."""
    loc = (field or {}).get("localized") if isinstance(field, dict) else None
    return str(next(iter((loc or {}).values()), ""))[:80]

def _elements(parsed: dict) -> list:
    """The `elements` list of a versioned-REST collection response."""
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
    return [r for r in (data.get("elements") or []) if isinstance(r, dict)]

def _author_urn(transport, account: dict) -> tuple:
    """Member author URN: the account field, else resolved from /rest/people/(id=~)."""
    if account["member_urn"]:
        return account["member_urn"], ""
    parsed = _rest(transport, account, "GET", "rest/people/(id=~)")
    mid = str((parsed.get("data") or {}).get("id") or "").strip() if parsed["ok"] else ""
    if not mid:
        return "", (f"BAD_CONFIG: no member_urn on '{account['key']}' and the " "profile lookup failed — " + parsed["error"])
    return f"urn:li:person:{mid}", ""

def _org_urns(transport, account: dict, first_only: bool = False) -> tuple:
    """Administered org URNs (403 surfaces ACCESS_DENIED verbatim); first_only
    returns the first one."""
    urn, err = _author_urn(transport, account)
    if err or first_only:
        return urn, err
    parsed = _rest(transport, account, "GET", "rest/organizationAuthorizations",
                   query={"q": "member", "member": urn, "count": 100})
    if not parsed["ok"]:
        return [], parsed["error"]

    def org_of(row):
        return str(row.get("organizationTarget") or row.get("organization-target") or row.get("organization") or "").strip()
    return [u for u in map(org_of, _elements(parsed)) if u], ""

def _op_post(params, run_ctx, account, transport, org_mode=False) -> tuple:
    """li_post / li_post_org: commentary + optional link or image."""
    err = _budget_refused(account["key"], "li_post_per_day", DEFAULT_POST_PER_DAY)
    if err:
        return False, err
    text = _txt(params, "commentary", run_ctx) or _txt(params, "text", run_ctx)
    if not text:
        return False, "BAD_CONFIG: commentary is required"
    if len(text) > MAX_COMMENTARY_CHARS:
        return False, f"COMMENTARY_TOO_LONG: {len(text)} chars — max {MAX_COMMENTARY_CHARS}"
    if org_mode:
        author = str(params.get("org_urn") or "").strip()
        if not author:
            author, err = _org_urns(transport, account, first_only=True)
    else:
        author, err = _author_urn(transport, account)
    if err:
        return False, err
    body = {"author": author, "commentary": text, "visibility": "PUBLIC",
            "lifecycleState": "PUBLISHED", "distribution": {
                "feedDistribution": "MAIN_FEED", "targetEntities": [],
                "thirdPartyDistributionChannels": []},
            "isReshareDisabledByAuthor": False}
    link = str(params.get("link") or "").strip()
    src, err = _media_source(params, transport, account)
    if err:
        return False, err
    image_urn = ""
    if src is not None:
        image = transport.register_image(src, author, src.get("mime") or "image/jpeg")
        if not image.get("ok"):
            return False, _scrub(image.get("error") or "image upload failed")
        image_urn = str(image.get("image_urn") or "").strip()
        if not image_urn:
            return False, ("IMAGE_UPLOAD_NO_URN: the bridge uploaded the bytes but " "LinkedIn answered without an image URN")
        body["content"] = {"media": {"id": image_urn}}
        _journal("image_uploaded", account=account["key"], image_urn=image_urn[:64])
    elif link:
        title = _txt(params, "link_title", run_ctx)
        article = {"source": link}
        if title:
            article["title"] = title[:400]
        body["content"] = {"article": article}
    parsed = _rest(transport, account, "POST", "rest/posts", json_body=body)
    if not parsed["ok"]:
        return False, parsed["error"]
    post_urn = parsed["linkedin_id"]
    _set_vars(run_ctx, {"post": {"post_urn": post_urn, "author": author,
                                 "account": account["key"], "mode": transport.kind,
                                 "image_urn": image_urn, "link": link}})
    _audit("post.published", account=account["key"], author=author[:64], mode=transport.kind,
           post_urn=post_urn[:64], image=bool(src), org=org_mode)
    _journal("published", account=account["key"], post_urn=post_urn[:64])
    _emit("custom.linkedin.post", {"account": account["key"], "post_urn": post_urn[:64],
                                   "kind": "org_post" if org_mode else "post", "author": author[:64]})
    detail = (f"{'organization post' if org_mode else 'post'} published on " f"{author[:48]} ({transport.kind})")
    detail += f": {post_urn[:64]}" if post_urn else \
        "; the URN rides the x-linkedin-id header — resolve it with li_read_posts"
    return True, detail

def _op_post_delete(params, run_ctx, account, transport) -> tuple:
    post_urn = str(params.get("post_urn") or "").strip()
    if not post_urn:
        return False, "BAD_CONFIG: post_urn is required"
    err = _budget_refused(account["key"], "li_post_per_day", DEFAULT_POST_PER_DAY)
    if err:
        return False, err
    parsed = _rest(transport, account, "DELETE", f"rest/posts/{_urn_quote(post_urn)}")
    if not parsed["ok"]:
        return False, parsed["error"]
    _audit("post.deleted", account=account["key"], post_urn=post_urn[:64])
    _journal("post_deleted", account=account["key"], post_urn=post_urn[:64])
    return True, f"post {post_urn[:56]} deleted"

def _op_organizations(params, run_ctx, account, transport) -> tuple:
    """Organizations the member administers; a denied product surfaces
    ACCESS_DENIED verbatim."""
    urns, err = _org_urns(transport, account)
    if err:
        return False, err
    rows = [{"organization_urn": u} for u in urns[:_lim(params, "limit", 50, 100)]]
    _set_vars(run_ctx, {"organizations": rows})
    _journal("organizations", account=account["key"], count=len(rows))
    return True, f"{len(rows)} administered organization(s)"

def _op_read_profile(params, run_ctx, account, transport) -> tuple:
    parsed = _rest(transport, account, "GET", "rest/people/(id=~)")
    if not parsed["ok"]:
        return False, parsed["error"]
    data = parsed.get("data") or {}
    name = " ".join(x for x in (_local_name(data.get("firstName")), _local_name(data.get("lastName"))) if x)
    member_id = str(data.get("id") or "")
    _set_vars(run_ctx, {"profile": {"member_id": member_id, "name": name,
                                    "member_urn": f"urn:li:person:{member_id}" if member_id else "",
                                    "vanity_name": str(data.get("vanityName") or "")}})
    _journal("profile_read", account=account["key"])
    return True, f"profile {name or member_id} (urn:li:person:{member_id or '?'})"

def _op_read_posts(params, run_ctx, account, transport) -> tuple:
    author = str(params.get("org_urn") or "").strip()
    err = ""
    if not author:
        author, err = _author_urn(transport, account)
    if err:
        return False, err
    parsed = _rest(transport, account, "GET", "rest/posts", query={"q": "author", "author": author,
                          "count": _lim(params, "limit", 10, 100),
                          "sortBy": "LAST_MODIFIED"})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = _elements(parsed)
    _set_vars(run_ctx, {"posts": rows, "author": author})
    last = str((rows[0] if rows else {}).get("commentary") or "")[:80]
    return True, (f"{len(rows)} post(s) read from {author[:48]}"
                  + (f"; latest: {last}" if last else ""))

def _op_read_comments(params, run_ctx, account, transport) -> tuple:
    post_urn = str(params.get("post_urn") or "").strip()
    if not post_urn:
        return False, "BAD_CONFIG: post_urn is required"
    parsed = _rest(transport, account, "GET",
                   f"rest/socialActions/{_urn_quote(post_urn)}/comments", query={"count": _lim(params, "limit", 25, 100)})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = _elements(parsed)
    _set_vars(run_ctx, {"comments": rows, "post_urn": post_urn})
    return True, f"{len(rows)} comment(s) on {post_urn[:48]}"

def _op_comment(params, run_ctx, account, transport) -> tuple:
    post_urn = str(params.get("post_urn") or "").strip()
    text = _txt(params, "message", run_ctx) or _txt(params, "text", run_ctx)
    if not post_urn or not text:
        return False, ("BAD_CONFIG: post_urn and message are required ({text} " "carries the run draft)")
    err = _budget_refused(account["key"], "li_comment_per_hour", DEFAULT_COMMENT_PER_HOUR)
    if err:
        return False, err
    author, err = _author_urn(transport, account)
    if err:
        return False, err
    parsed = _rest(transport, account, "POST",
                   f"rest/socialActions/{_urn_quote(post_urn)}/comments", json_body={"actor": author, "object": post_urn,
                              "message": {"text": text[:1200]}})
    if not parsed["ok"]:
        return False, parsed["error"]
    data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
    comment_urn = str(data.get("$URN") or (data.get("value") or {}).get("$URN") or "")[:80]
    _audit("comment.posted", account=account["key"], post_urn=post_urn[:64], comment_urn=comment_urn[:64])
    _journal("commented", account=account["key"], post_urn=post_urn[:64])
    _emit("custom.linkedin.post", {"account": account["key"], "kind": "comment",
                                   "post_urn": post_urn[:64], "comment_urn": comment_urn[:64]})
    return True, (f"comment posted on {post_urn[:48]}"
                  + (f": {comment_urn}" if comment_urn else ""))

def _op_metrics(params, run_ctx, account, transport) -> tuple:
    """Share statistics where the app's product grants it. A denied product
    surfaces ACCESS_DENIED verbatim — no fake zeros."""
    post_urn = str(params.get("post_urn") or "").strip()
    org_urn = str(params.get("org_urn") or "").strip()
    if post_urn:
        path, query = f"rest/socialActions/{_urn_quote(post_urn)}", None
        label = f"post {post_urn[:48]}"
    elif org_urn:
        path = "rest/organizationalEntityShareStatistics"
        query = {"q": "organizationalEntity", "organizationalEntity": org_urn}
        label = f"organization {org_urn[:48]}"
    else:
        author, err = _author_urn(transport, account)
        if err:
            return False, err
        path, query = "rest/memberShareStatistics", {"q": "member", "member": author}
        label = f"member {author[:48]}"
    parsed = _rest(transport, account, "GET", path, query=query)
    if not parsed["ok"]:
        return False, parsed["error"]   # 403 -> ACCESS_DENIED verbatim
    rows = _elements(parsed) or [parsed.get("data") or {}]
    _set_vars(run_ctx, {"metrics": rows, "scope": label})
    _journal("metrics", account=account["key"], scope=label[:64])
    stats = rows[0] if isinstance(rows[0], dict) else {}
    likes = (stats.get("totalShareStatistics") or {}).get("totalLikes")
    return True, (f"share statistics for {label}"
                  + (f", totalLikes={likes}" if likes is not None else ""))

def _op_refresh_token(params, run_ctx, account, transport) -> tuple:
    """Force the refresh_token grant now (normally automatic)."""
    row = _cached_row(account["key"])
    res = _refresh_token(account, row[2] or account["refresh_token"])
    if not res.get("ok"):
        _refuse("TOKEN_REFRESH_FAILED", account["key"])
        return False, f"TOKEN_REFRESH_FAILED: {_scrub(res.get('error', ''))}"
    globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
    ttl_days = round(int(res.get("expires_in", DEFAULT_TOKEN_TTL_S)) / 86400)
    return True, (f"member token refreshed for account '{account['key']}' (~{ttl_days} "
                  "days; the refresh token itself lives 365 days); cached in the fs "
                  "jail; token_expires_at=" + (_expiry_iso(account["key"]) or "unknown"))

def _verify_sig(body: str, app_secret: str, sig_header: str) -> bool:
    """X-LinkedIn-Signature: HMAC-SHA256 of the raw body with the app secret."""
    provided = (sig_header or "").strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:].strip()
    if not provided or not app_secret:
        return False
    digest = hmac.new(app_secret.encode(), body.encode(), hashlib.sha256).digest()
    return any(hmac.compare_digest(provided, s)
               for s in (digest.hex(), base64.b64encode(digest).decode()))

def _agent_event(payload, account_id: str) -> list:
    """Canonical AgentEvent list; unknown shapes become 'unknown', never fatal."""
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    unknown = {"provider": "linkedin", "type": "unknown", "account_id": account_id,
               "ts": now, "field": "", "verb": "", "actor_id": "", "actor_name": "",
               "target_id": "", "text": "", "raw_excerpt": ""}
    if not isinstance(payload, dict):
        return [dict(unknown, raw_excerpt=str(payload)[:400])]
    inner = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    entries, body = [], inner.get("body") or payload.get("body")
    if isinstance(body, list):
        entries = [e for e in body if isinstance(e, dict)]
    elif isinstance(body, dict):
        entries = [body]
    if not entries:  # topic-name envelopes: {"socialActivityUpdates": [...]}
        for val in payload.values():
            if isinstance(val, list):
                entries.extend(e for e in val if isinstance(e, dict))
            elif isinstance(val, dict) and val is not inner:
                entries.append(val)
    events = []
    for entry in (entries or [payload])[:WEBHOOK_EVENTS_CAP]:
        ev = dict(unknown)
        ev["actor_id"] = str(entry.get("actor") or entry.get("from") or "")[:64]
        ev["target_id"] = str(entry.get("socialActivity") or entry.get("activity")
                              or entry.get("shareUrn") or entry.get("postUrn")
                              or entry.get("organizationUrn") or "")[:64]
        ev["text"] = str(entry.get("commentText") or entry.get("comment") or "")[:500]
        kind = str(entry.get("socialActivityActivityType") or entry.get("activityType") or "").upper()
        if kind in ACTIVITY_TYPES:
            ev["type"] = ACTIVITY_TYPES[kind]
            ev["field"], ev["verb"] = "socialActivity", "add"
        else:
            keys = " ".join(str(k) for k in entry.keys()).lower()
            ev["type"] = ("comment.created" if "comment" in keys
                          else "reaction.created" if "reaction" in keys or "like" in keys
                          else "post.updated" if "share" in keys or "post" in keys
                          or "activity" in keys else "unknown")
            ev["field"] = str(entry.get("field") or "")[:40]
        if ev["type"] == "unknown":
            ev["raw_excerpt"] = json.dumps(entry, ensure_ascii=False)[:400]
        events.append(ev)
    return events

def _dedupe_seen(body: str) -> bool:
    """True when this exact body arrived within the dedupe window (1 h)."""
    path = CTX.data_path("dedupe.jsonl")
    h, rows, seen = hashlib.sha256(body.encode()).hexdigest(), [], False
    now = time.time()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for ln in fh:
                try:
                    ts, hh = ln.strip().split("|", 1)
                except ValueError:
                    continue
                if now - float(ts) < DEDUPE_H * 3600:
                    rows.append((ts, hh))
                    seen = seen or hh == h
        if not seen:
            rows.append((str(now), h))
        tmp = str(path) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            for ts, hh in rows[-DEDUPE_ROWS_CAP:]:
                fh.write(f"{ts}|{hh}\n")
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 — dedupe is best-effort, never fatal
        pass
    return seen

def _submit_for_event(ev: dict, payload_json: str) -> None:
    """Route one canonical event into a REAL kernel task via li_tasks_json
    ({event_type: {agent_id, task_name?, tree}}; a "*" key matches all)."""
    raw = _secret("li_tasks_json")
    try:
        tmap = json.loads(raw) if raw else {}
    except ValueError:
        tmap = {}
    if not isinstance(tmap, dict):
        tmap = {}
    mapping = tmap.get(ev["type"])
    if not isinstance(mapping, dict):
        mapping = tmap.get("*")
    if not isinstance(mapping, dict) or not isinstance(mapping.get("tree"), dict):
        return
    try:
        agent_id = int(mapping.get("agent_id") or _cfg("li_webhook_agent_id"))
    except (TypeError, ValueError):
        return
    repl = {"{{event_json}}": payload_json[:8000], "{{event_type}}": ev["type"],
            "{{event_text}}": ev.get("text") or "", "{{event_actor}}": ev.get("actor_id") or "",
            "{{event_target}}": ev.get("target_id") or "", "{{account_id}}": ev.get("account_id") or ""}

    def walk(node):
        if isinstance(node, str):
            for k, v in repl.items():
                node = node.replace(k, v)
            return node
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        return [walk(x) for x in node] if isinstance(node, list) else node

    name = str(mapping.get("task_name") or f"LinkedIn {ev['type']}")[:120]
    ok, detail = CTX.tasks_submit(agent_id, name, walk(mapping["tree"]))
    _journal("task_trigger", event_type=ev["type"], ok=bool(ok), detail=str(detail)[:160])
    if not ok:
        CTX.log("warn", f"webhook task refused: {_scrub(detail)}")

def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4: one webhook delivery, verified fail-closed — no app_secret
    or a bad X-LinkedIn-Signature is refused + audited (no GET handshake)."""
    global CTX
    CTX = ctx
    body = str(event.get("raw_text") or "")
    sig = (event.get("headers") or {}).get("x-linkedin-signature", "")
    err, pool = _accounts()
    if err or not any(a["app_secret"] for a in pool.values()):
        reason = ("li_accounts_json missing or invalid" if err
                  else "no account has app_secret set")
        _emit("custom.linkedin.webhook.rejected_no_secret", {"ip": event.get("ip"), "reason": reason})
        raise ValueError("401 refused: webhook verification is fail-closed")
    if not any(_verify_sig(body, a["app_secret"], sig)
               for a in pool.values() if a["app_secret"]):
        _emit("custom.linkedin.webhook.rejected_bad_hmac", {"ip": event.get("ip"), "reason": "bad or missing signature"})
        ctx.log("warn", "linkedin webhook refused: X-LinkedIn-Signature mismatch")
        _audit("webhook.rejected", reason="bad_hmac", ip=str(event.get("ip")))
        raise ValueError("401 refused: X-LinkedIn-Signature mismatch")
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    cap = _int_cfg("li_webhook_max_per_hour", DEFAULT_MAX_PER_HOUR, 1, 10000)
    if not _counter("rate", "webhook", time.strftime("%Y%m%d%H"), cap):
        _journal("rate_capped", ip=event.get("ip"))
        raise ValueError("webhook hourly cap reached — retry later")
    if _dedupe_seen(body):
        _journal("skipped_duplicate")
        return
    events = _agent_event(payload, "")
    payload_json = json.dumps(payload, ensure_ascii=False)[:8000]
    for ev in events:
        _journal("event", type=ev["type"], actor=ev["actor_id"], target=ev["target_id"], text=ev["text"][:160])
    _emit("custom.linkedin.event", {"count": len(events), "types": sorted({e["type"] for e in events})})
    for ev in events:
        _submit_for_event(ev, payload_json)

def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    err, pool = _accounts()
    state = _direct_limit_state(pool) if pool else {}
    dolphins = sum(1 for a in pool.values() if a["connection_mode"] == "dolphin")
    ctx.log("info", f"linkedin-connector loaded — versioned REST ({API_HOST}), "
                    f"LinkedIn-Version {_version()}, {len(pool)} account(s)"
                    + (f" ({dolphins} dolphin)" if pool else "")
                    + (f"; direct-mode limit {state.get('limit')}/" f"{state.get('count')} (policy {state.get('policy')})"
                       if pool else "") + ("" if not err else f"; {err}"))

def on_unload(ctx) -> None:
    _disconnect()
    ctx.log("info", "linkedin-connector unloaded — cached token dropped")

def _dispatch(op, params: dict, run_ctx: dict) -> tuple:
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

def action_li_post(params: dict, run_ctx: dict) -> tuple:
    """`li_post`: {commentary|text, link?, image_url|image_path|image_base64?,
    image_mime?, link_title?, account?} -> {li.post}."""
    return _dispatch(_op_post, params, run_ctx)

def action_li_post_org(params: dict, run_ctx: dict) -> tuple:
    """`li_post_org`: {org_urn?, commentary|text, link?, image...?, account?}."""
    return _dispatch(partial(_op_post, org_mode=True), params, run_ctx)

def action_li_post_delete(params: dict, run_ctx: dict) -> tuple:
    """`li_post_delete`: {post_urn, account?}."""
    return _dispatch(_op_post_delete, params, run_ctx)

def action_li_organizations(params: dict, run_ctx: dict) -> tuple:
    """`li_organizations`: {limit?, account?} -> {li.organizations}."""
    return _dispatch(_op_organizations, params, run_ctx)

def action_li_read_profile(params: dict, run_ctx: dict) -> tuple:
    """`li_read_profile`: {account?} -> {li.profile}."""
    return _dispatch(_op_read_profile, params, run_ctx)

def action_li_read_posts(params: dict, run_ctx: dict) -> tuple:
    """`li_read_posts`: {org_urn?, limit?, account?} -> {li.posts}."""
    return _dispatch(_op_read_posts, params, run_ctx)

def action_li_read_comments(params: dict, run_ctx: dict) -> tuple:
    """`li_read_comments`: {post_urn, limit?, account?} -> {li.comments}."""
    return _dispatch(_op_read_comments, params, run_ctx)

def action_li_comment(params: dict, run_ctx: dict) -> tuple:
    """`li_comment`: {post_urn, message|text, account?} — hourly-guarded."""
    return _dispatch(_op_comment, params, run_ctx)

def action_li_metrics(params: dict, run_ctx: dict) -> tuple:
    """`li_metrics`: {post_urn? | org_urn?, account?} -> {li.metrics}."""
    return _dispatch(_op_metrics, params, run_ctx)

def action_li_refresh_token(params: dict, run_ctx: dict) -> tuple:
    """`li_refresh_token`: {account?} — force the refresh grant now."""
    return _dispatch(_op_refresh_token, params, run_ctx)

def action_li_accounts(params: dict, run_ctx: dict) -> tuple:
    """`li_accounts`: pool status — flags only, no tokens."""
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
               "token": bool(acc["access_token"] or cached[0]),
               "refresh": bool(acc["refresh_token"] or cached[2]),
               "client_id": acc["client_id"], "member_urn": acc["member_urn"],
               "app_secret": bool(acc["app_secret"]), "profile_id": acc["profile_id"],
               "token_expires_at": _expiry_iso(acc["key"]) or "unknown"}
        if acc["connection_mode"] == "dolphin":
            if bridge_ok is None:
                probe = _http("GET", f"{_bridge_url()}/health")
                bridge_ok = bool(probe.get("ok")) or bool(probe.get("status"))
            row["bridge"] = "up" if bridge_ok else "DOWN"
        rows.append(row)
    stamps = [e for e in (_cached_row(a["key"])[1] for a in pool.values()) if e > 0]
    expiry = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(min(stamps))) if stamps else "unknown"
    _set_vars(run_ctx, {"accounts": rows, "token_expires_at": expiry, "direct":
                        {k: state[k] for k in ("count", "limit", "policy", "over_limit")}})
    _journal("accounts_card", count=len(rows))
    summary = (f"{len(rows)} account(s); direct {state['count']}/{state['limit']} " f"(policy {state['policy']}"
               + (", OVER LIMIT" if state["over_limit"] else "") + f"); token_expires_at={expiry}")
    lines = [f"- {r['account']}: mode={r['mode']}"
             + ("" if r["mode"] == "direct" else
                f", profile={r['profile_id'] or 'MISSING'}"
                + (f", bridge={r.get('bridge')}" if "bridge" in r else ""))
             + f", token={'yes' if r['token'] else 'NO'}"
             + f", refresh={'yes' if r['refresh'] else 'NO'}"
             + f", client_id={r['client_id'] or '-'}" + f", member_urn={r['member_urn'] or '-'}"
             + f", app_secret={'yes' if r['app_secret'] else 'NO'}"
             + f", token_expires_at={r['token_expires_at']}" for r in rows]
    return True, summary + "\n" + "\n".join(lines)

def action_li_events_tail(params: dict, run_ctx: dict) -> tuple:
    """`li_events_tail`: {n?} -> {li.events}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    rows = []
    try:
        with open(CTX.data_path(EVENTS_JOURNAL), "r", encoding="utf-8") as fh:
            for ln in fh:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    rows = rows[-_lim(params, "n", 10, 100):]
    _set_vars(run_ctx, {"events": rows})
    lines = [f"{r.get('ts')} [{r.get('note')}] {r.get('type', '')} {str(r.get('text', ''))[:60]}"
             for r in rows]
    return True, "\n".join(lines) or "no linkedin webhook events yet"
