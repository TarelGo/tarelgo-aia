# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — tiktok-connector: TikTok via the official Content Posting
API with a per-account transport switch (Plugin API 1.4).

Two connection modes, chosen PER ACCOUNT in the `tt_accounts_json`
secret — never globally:

    direct   — plain HTTPS to open.tiktokapis.com through ctx.http.
               Publishing (video/photo) and metric reads for accounts
               under an AUDITED app. Without the audit every direct post
               is forced to privacy SELF_ONLY (invisible to everyone but
               the creator) with a loud warning — the connector does not
               hide that from the tree.
               IMPORTANT (per the TZ): the official TikTok API has NO
               endpoints for likes, follows or comment replies — direct
               mode refuses those with ACTION_REQUIRES_DOLPHIN.
    dolphin  — social actions (like / unlike / follow / unfollow /
               comment) run through the account's Dolphin Anty browser
               profile: the local bridge sidecar drives tiktok.com pages
               over CDP from the profile's own IP/fingerprint, and
               performs proxied API calls plus binary FILE_UPLOAD chunks
               the kernel transport cannot carry.

Uniform contract: both transports implement the same
connect / execute / disconnect seam — callers never learn which mode is
in play.

Token lifecycle: a TikTok access token lives 24 h, the refresh token 365
days. The connector refreshes AUTOMATICALLY (fs-jail cache + one forced
retry on invalid-token errors), so a patrol tree never dies of an expired
token. `tt_refresh_token` forces a refresh on demand.

Rate guards (local, per access token, in the fs jail):
    - publish-init 6/min, reads 20/min, status polls 30/min (the official
      per-token ceilings) — exceeded locally, refused BEFORE TikTok does;
    - READ requests back off exponentially on 429; WRITES (publishes)
      refuse loudly on the first hit — a blind retry would double-post.

Inbound (ingest door, API 1.4): TikTok webhook deliveries are verified
fail-closed against the account's client_secret (TikTok-Signature =
"t=<ts>,s=" + HMAC-SHA256(client_secret, "<ts>.<body>"), with a replay
window), parsed into the canonical AgentEvent schema (unknown payloads
become type "unknown" WITHOUT crashing) and journalled; an optional
per-event tree map triggers REAL kernel tasks.

Security posture:
  - client secrets / tokens live only in the Fernet-encrypted
    `tt_accounts_json` secret (plus the fs-jail refresh cache) and are
    scrubbed from every error, log and journal line;
  - dolphin mode stores NO proxy credentials: proxies belong to the
    Dolphin profile config, the bridge reads them from Anty at call time;
  - the API host is FIXED (open.tiktokapis.com; the upload host
    open-upload.tiktokapis.com is only reachable from the bridge) — a
    prompt-injected tree cannot aim tokens anywhere else.

Plugin-to-plugin rule of the pack: no plugin imports another plugin.
Composition happens in trees; tt_accounts that ride Dolphin profiles use
the dolphin-connector plugin (namespace "tiktok") and the bridge sidecar
shipped next to this file.
"""
import base64
import hashlib
import hmac
import json
import sqlite3
import threading
import time
import urllib.parse
from contextlib import closing

CTX = None

API_HOST = "open.tiktokapis.com"
UPLOAD_HOST = "open-upload.tiktokapis.com"   # bridge-only binary upload host
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8080"

EVENTS_JOURNAL = "events.jsonl"
STATE_DB = "state.db"
JOURNAL_LINE_CAP = 3000
DEDUPE_H = 1                                 # identical-body window (hours)
DEFAULT_MAX_PER_HOUR = 60
DEFAULT_MAX_AGE_S = 600                      # TikTok-Signature replay window
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)             # exponential ladder, READS only
RATE_ERROR_CODES = {"rate_limit_exceeded", "audience_mismatch",
                    "protocol_rate_limit_exceeded"}
TOKEN_ERROR_CODES = {"invalid_access_token", "access_token_invalid",
                     "token_expired"}
MAX_ACCOUNTS = 50
DEFAULT_INIT_PER_MIN = 6
DEFAULT_READ_PER_MIN = 20
DEFAULT_STATUS_PER_MIN = 30
TOKEN_MARGIN_S = 600                         # refresh 10 min before expiry
ACCESS_TOKEN_TTL_S = 86400                   # official: 24 h
VIDEO_TITLE_MAX = 2200                       # caption limit for video posts
PHOTO_TITLE_MAX = 90                         # title limit for photo posts
PHOTO_DESC_MAX = 4000
PHOTO_IMAGES_MAX = 35

SOCIAL_OPS = ("tt_like", "tt_unlike", "tt_follow", "tt_unfollow", "tt_comment")

RATE_LOCK = threading.Lock()


# ------------------------------------------------------------- tiny helpers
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
    base = _cfg("bridge_url", DEFAULT_BRIDGE_URL).rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    return base


def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — tests patch this; production goes through
    ctx.http (host allowlist enforced by the kernel)."""
    return CTX.http(method, url, headers=headers or {}, body=body, timeout=15.0)


def _tokens() -> list[str]:
    """Every credential that must never appear in an output string."""
    out = []
    for acc in (_accounts()[1] or {}).values():
        for key in ("access_token", "refresh_token", "client_secret"):
            val = str((acc or {}).get(key) or "")
            if val:
                out.append(val)
    bridge = _secret("tt_bridge_token")
    if bridge:
        out.append(bridge)
    out.extend(_cached_tokens())
    return out


def _scrub(text: str) -> str:
    out = str(text)
    for tok in _tokens():
        if tok:
            out = out.replace(tok, "***")
    return out[:400]


# -------------------------------------------------------------- accounts
def _accounts() -> tuple[str, dict]:
    """(error, pool) — the admin-edited tt_accounts_json secret:
    {key: {connection_mode, client_key, client_secret, access_token,
           refresh_token, open_id, app_audited, profile_id}}."""
    raw = _secret("tt_accounts_json")
    if not raw:
        return ("BAD_CONFIG: no tt_accounts_json secret — fill the account "
                "pool on the Plugins page (see the plugin README for the "
                "JSON shape)", {})
    try:
        data = json.loads(raw)
    except ValueError:
        return ("BAD_CONFIG: tt_accounts_json is not valid JSON", {})
    if not isinstance(data, dict) or not data:
        return ("BAD_CONFIG: tt_accounts_json must be a non-empty object "
                "of account entries", {})
    pool = {}
    for key, val in list(data.items())[:MAX_ACCOUNTS]:
        if not isinstance(val, dict):
            continue
        acc = {
            "key": str(key)[:64],
            "connection_mode":
                str(val.get("connection_mode") or "direct").strip().lower(),
            "client_key": str(val.get("client_key") or "").strip(),
            "client_secret": str(val.get("client_secret") or "").strip(),
            "access_token": str(val.get("access_token") or "").strip(),
            "refresh_token": str(val.get("refresh_token") or "").strip(),
            "open_id": str(val.get("open_id") or "").strip(),
            "app_audited":
                str(val.get("app_audited") or "") in ("1", "true", "yes"),
            "profile_id": str(val.get("profile_id") or "").strip(),
        }
        if acc["connection_mode"] not in ("direct", "dolphin"):
            acc["connection_mode"] = "direct"
        pool[acc["key"]] = acc
    if not pool:
        return ("BAD_CONFIG: tt_accounts_json has no valid account entries",
                {})
    return "", pool


def _pick_account(params: dict, pool: dict) -> tuple[dict, str]:
    asked = str(params.get("account") or "").strip()
    if asked:
        if asked not in pool:
            return {}, (f"BAD_CONFIG: account '{asked[:40]}' is not in "
                        "tt_accounts_json — known: "
                        + ", ".join(list(pool)[:10]))
        return pool[asked], ""
    first = next(iter(pool))
    return pool[first], ""


# ---------------------------------------------- direct-mode pool validation
def _direct_limit_state(pool: dict) -> dict:
    """(count of direct accounts, limit, policy) — the built-in rule that
    keeps 'direct' for ONE audited app's account and pushes pools to
    dolphin."""
    count = sum(1 for a in pool.values() if a["connection_mode"] == "direct")
    limit = _int_cfg("direct_accounts_limit", 1, 1, 1000)
    policy = _cfg("direct_mode_policy", "refuse").strip().lower()
    if policy not in ("refuse", "warn"):
        policy = "refuse"
    return {"count": count, "limit": limit, "policy": policy,
            "over_limit": count > limit}


# ------------------------------------------------------- token refresh cache
def _token_db():
    path = CTX.data_path(STATE_DB)
    return closing(sqlite3.connect(path, timeout=15))


def _cached_token(account_key: str) -> tuple[str, float]:
    """(token, expires_at) from the fs-jail refresh cache; '' when absent
    or within the refresh margin."""
    if CTX is None:
        return "", 0.0
    try:
        with _token_db() as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL,"
                        " refresh TEXT DEFAULT '')")
            row = con.execute(
                "SELECT token, expires, refresh FROM tokens WHERE key=?",
                [f"tt:{account_key}"]).fetchone()
            if row and float(row[1] or 0) > time.time() + TOKEN_MARGIN_S:
                return str(row[0] or ""), float(row[1])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass
    return "", 0.0


def _cached_refresh(account_key: str) -> str:
    if CTX is None:
        return ""
    try:
        with _token_db() as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL,"
                        " refresh TEXT DEFAULT '')")
            row = con.execute("SELECT refresh FROM tokens WHERE key=?",
                              [f"tt:{account_key}"]).fetchone()
            return str(row[0] or "") if row else ""
    except Exception:  # noqa: BLE001
        return ""


def _store_cached_token(account_key: str, token: str, refresh: str,
                        ttl_s: float) -> None:
    if CTX is None or not token:
        return
    try:
        with _token_db() as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL,"
                        " refresh TEXT DEFAULT '')")
            con.execute("INSERT INTO tokens(key, token, expires, refresh) "
                        "VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                        "token=excluded.token, expires=excluded.expires, "
                        "refresh=CASE WHEN excluded.refresh='' "
                        "THEN tokens.refresh ELSE excluded.refresh END",
                        [f"tt:{account_key}", token,
                         time.time() + max(60.0, float(ttl_s)), refresh])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass


def _cached_tokens() -> list[str]:
    """All cached tokens, for scrubbing."""
    if CTX is None:
        return []
    try:
        with _token_db() as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL,"
                        " refresh TEXT DEFAULT '')")
            rows = con.execute("SELECT token, refresh FROM tokens").fetchall() \
                or []
            out = []
            for r in rows:
                out.extend([str(v) for v in r if v])
            return out
    except Exception:  # noqa: BLE001
        return []


def _refresh_token(account: dict, refresh_token: str) -> dict:
    """POST /v2/oauth/token/ grant_type=refresh_token. Returns
    {ok, error?, access_token?, refresh_token?, expires_in?} — never
    raises."""
    if not account["client_key"] or not account["client_secret"]:
        return {"ok": False, "error": ("BAD_CONFIG: account "
                f"'{account['key']}' has no client_key/client_secret — "
                "the token refresh needs both")}
    if not refresh_token:
        return {"ok": False, "error": ("BAD_CONFIG: account "
                f"'{account['key']}' has no refresh_token — paste one from "
                "the Login Kit flow or authorize the account again")}
    url = f"https://{API_HOST}/v2/oauth/token/"
    form = {"client_key": account["client_key"],
            "client_secret": account["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": refresh_token}
    resp = _http("POST", url,
                 headers={"Content-Type": "application/x-www-form-urlencoded"},
                 body=urllib.parse.urlencode(form))
    try:
        data = json.loads(resp.get("text") or "{}")
    except ValueError:
        data = {}
    if not resp.get("ok"):
        return {"ok": False,
                "error": _scrub(f"token refresh failed (HTTP "
                                f"{resp.get('status')}): {str(data)[:200]}")}
    token = str((data or {}).get("access_token") or "").strip()
    if not token:
        return {"ok": False,
                "error": _scrub("token refresh answered without an "
                                f"access_token: {str(data)[:200]}")}
    new_refresh = str((data or {}).get("refresh_token") or "").strip()
    expires_in = int((data or {}).get("expires_in") or ACCESS_TOKEN_TTL_S)
    _store_cached_token(account["key"], token, new_refresh,
                        max(60, expires_in - TOKEN_MARGIN_S))
    _journal("token_refreshed", account=account["key"],
             ttl_hours=round(expires_in / 3600, 1))
    return {"ok": True, "access_token": token, "refresh_token": new_refresh,
            "expires_in": expires_in}


def _effective_token(account: dict) -> str:
    """The freshest access token: fs-jail cache -> secret. A cache token
    inside the refresh margin triggers an automatic refresh first."""
    cached, _ = _cached_token(account["key"])
    if cached:
        return cached
    if account.get("refresh_token") or _cached_refresh(account["key"]):
        refreshed = _refresh_token(account,
                                   _cached_refresh(account["key"])
                                   or account["refresh_token"])
        if refreshed.get("ok"):
            return str(refreshed["access_token"])
        # fall through to the static token — the API call will report the
        # real error and the one-retry ladder gets another chance
        CTX.log("warn", f"auto refresh failed for '{account['key']}': "
                        f"{_scrub(refreshed.get('error', ''))}")
    return account["access_token"]


# ---------------------------------------------------------------- journal
def _journal(note: str, **fields) -> None:
    if CTX is None:
        return
    try:
        path = CTX.data_path(EVENTS_JOURNAL)
        line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "note": note}
        line.update(fields)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False)[:JOURNAL_LINE_CAP] + "\n")
    except Exception:  # noqa: BLE001 — the journal is best-effort
        pass


def _emit(event: str, data: dict) -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit(event, data)
    except Exception:  # noqa: BLE001 — event bus is API 2.0+
        pass
    CTX.log("info", f"{event}: {json.dumps(data, ensure_ascii=False)[:160]}")


# ------------------------------------------------------------- transports
class DirectTransport:
    """open.tiktokapis.com through ctx.http — fixed host, no surprises."""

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
            headers["Content-Type"] = "application/json; charset=UTF-8"
            body = json.dumps(json_body, ensure_ascii=False)
        return _http(method.upper(), url, headers=headers, body=body)


class DolphinTransport:
    """open.tiktokapis.com THROUGH the account's Dolphin profile proxy and
    CDP page jobs over tiktok.com — the loopback bridge sidecar does the
    proxied call, the binary uploads and the browser work. No proxy data
    is stored here: the bridge resolves it from the Anty profile at call
    time."""

    kind = "dolphin"

    def __init__(self, account: dict):
        self.account = account

    def _bridge_post(self, endpoint: str, payload: dict) -> dict:
        url = f"{_bridge_url()}{endpoint}"
        headers = {"Content-Type": "application/json"}
        token = _secret("tt_bridge_token")
        if token:
            headers["X-Bridge-Token"] = token
        return _http("POST", url, headers=headers,
                     body=json.dumps(payload, ensure_ascii=False))

    def api_call(self, method: str, path: str, *, query=None,
                 json_body=None) -> dict:
        resp = self._bridge_post("/api", {
            "method": method.upper(), "path": str(path).lstrip("/"),
            "query": query or {}, "json_body": json_body,
            "access_token": _current_token(),
            "profile_id": self.account.get("profile_id"),
        })
        if resp.get("error") and not resp.get("status"):
            return {"ok": False, "status": 0, "data": None,
                    "error": (
                        "DOLPHIN_UNAVAILABLE: the TikTok bridge sidecar is "
                        f"not reachable at {_bridge_url()} — start it on "
                        "the Dolphin Anty host: python bridge/main.py serve "
                        "(see the plugin README)"),
                    "text": ""}
        try:
            data = json.loads(resp.get("text") or "{}")
        except ValueError:
            data = {}
        if int(resp.get("status") or 0) == 401 or data.get("code") == "BRIDGE_AUTH":
            return {"ok": False, "status": resp.get("status"),
                    "data": None,
                    "error": "DOLPHIN_UNAVAILABLE: bridge rejected the "
                             "X-Bridge-Token (set the same token in the "
                             "tt_bridge_token secret and TARELGO_BRIDGE_TOKEN "
                             "env of the bridge)",
                    "text": ""}
        return {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
                "data": data, "text": str(resp.get("text") or ""),
                "error": ""}

    def page_job(self, op: str, url: str, js: str = "",
                 timeout_s: int = 30) -> dict:
        """One CDP page job over the account's running Dolphin profile."""
        resp = self._bridge_post("/page", {
            "op": op, "url": url, "js": js, "timeout_s": timeout_s,
            "profile_id": self.account.get("profile_id"),
        })
        if resp.get("error") and not resp.get("status"):
            return {"ok": False, "error": "DOLPHIN_UNAVAILABLE: the TikTok "
                    f"bridge sidecar is not reachable at {_bridge_url()}"}
        try:
            data = json.loads(resp.get("text") or "{}")
        except ValueError:
            data = {}
        if int(resp.get("status") or 0) == 401 or data.get("code") == "BRIDGE_AUTH":
            return {"ok": False, "error": "DOLPHIN_UNAVAILABLE: bridge "
                    "rejected the X-Bridge-Token"}
        if not data.get("ok"):
            return {"ok": False, "error": _scrub(str(data.get("error")
                                                        or "page job failed"))}
        return {"ok": True, "result": data.get("result") or {}}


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
            msg = (f"DIRECT_MODE_LIMIT: {state['count']} accounts run in "
                   f"direct mode (limit {state['limit']}) — mass work "
                   "without browser isolation gets accounts blocked; "
                   "switch the pool to connection_mode=dolphin (Dolphin "
                   "Anty profiles) or raise direct_accounts_limit "
                   "deliberately")
            _journal("direct_mode_refused", account=account["key"],
                     count=state["count"], limit=state["limit"])
            _emit("custom.tiktok.refused",
                  {"code": "DIRECT_MODE_LIMIT", "account": account["key"]})
            return {}, None, msg
        if not account["access_token"] and not _cached_token(account["key"])[0]:
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has "
                              "no access_token — run the Login Kit flow "
                              "first (access_token + refresh_token)")
        if state["over_limit"]:
            CTX.log("warn", f"direct-mode over limit ({state['count']}/"
                            f"{state['limit']}) on account "
                            f"'{account['key']}' — policy=warn, proceeding")
        if not account["app_audited"]:
            CTX.log("warn", f"account '{account['key']}' runs on an "
                            "UNAUDITED app — direct posts are forced to "
                            "privacy SELF_ONLY and user-limited")
        globals()["_ACTIVE_TOKEN"] = _effective_token(account)
        return account, DirectTransport(), ""
    # dolphin mode
    if not account["profile_id"]:
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' is in "
                          "dolphin mode but has no profile_id — set the "
                          "Dolphin Anty profile id (see the "
                          "dolphin-connector plugin, "
                          "dolphin_ensure_account_profile with "
                          "namespace=tiktok)")
    globals()["_ACTIVE_TOKEN"] = _effective_token(account)
    return account, DolphinTransport(account), ""


def _disconnect() -> None:
    """disconnect(): HTTP is stateless — just drop the cached token."""
    globals()["_ACTIVE_TOKEN"] = ""


# ------------------------------------------------------- local rate guards
def _budget_db():
    path = CTX.data_path(STATE_DB)
    return closing(sqlite3.connect(path, timeout=15))


def _budget_ok(kind: str, account_key: str, max_per_period: int,
               period_s: int = 60) -> bool:
    """Sliding-window budget counter in the fs jail. Returns False when
    the budget for this period is spent."""
    if CTX is None:
        return True
    bucket = str(int(time.time() // period_s))
    with _budget_db() as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS budgets("
                    " key TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                    " PRIMARY KEY(key, bucket))")
        row = con.execute("SELECT count FROM budgets WHERE key=? AND bucket=?",
                          [f"{kind}:{account_key}", bucket]).fetchone()
        used = int(row[0]) if row else 0
        if used >= max_per_period:
            return False
        con.execute("INSERT INTO budgets(key, bucket, count) VALUES(?,?,1) "
                    "ON CONFLICT(key, bucket) DO UPDATE SET count=count+1",
                    [f"{kind}:{account_key}", bucket])
    return True


def _budget_exceeded(kind: str, account_key: str, cap: int) -> str:
    return (f"RATE_BUDGET_EXCEEDED: {kind} calls for account "
            f"'{account_key}' hit the local cap of {cap}/min — the "
            "official TikTok per-token ceiling; retry in a minute")


def _init_ok(account_key: str) -> bool:
    cap = _int_cfg("init_per_minute", DEFAULT_INIT_PER_MIN)
    return _budget_ok("init", account_key, cap)


def _read_ok(account_key: str) -> bool:
    cap = _int_cfg("read_per_minute", DEFAULT_READ_PER_MIN)
    return _budget_ok("read", account_key, cap)


def _status_ok(account_key: str) -> bool:
    cap = _int_cfg("status_per_minute", DEFAULT_STATUS_PER_MIN)
    return _budget_ok("status", account_key, cap)


# ------------------------------------------------- api call + backoff ladder
def _parse_api(resp: dict) -> dict:
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "text": str(resp.get("text") or ""), "error": "",
           "rate_limited": False, "token_invalid": False, "api_code": ""}
    text = out["text"]
    if resp.get("error") and not out["status"]:
        out["error"] = _scrub(resp["error"])
        return out
    if text:
        try:
            out["data"] = json.loads(text)
        except ValueError:
            out["data"] = None
    if out["ok"]:
        err = (out["data"] or {}).get("error") if isinstance(out["data"], dict) \
            else None
        code = str((err or {}).get("code") or "")
        out["api_code"] = code
        if code and code != "ok":
            out["ok"] = False
            out["error"] = _scrub(f"TikTok API error '{code}': "
                                  f"{(err or {}).get('message') or text[:200]}")
            if code in RATE_ERROR_CODES:
                out["rate_limited"] = True
            if code in TOKEN_ERROR_CODES:
                out["token_invalid"] = True
        return out
    gerr = (out["data"] or {}).get("error") if isinstance(out["data"], dict) \
        else None
    code = str((gerr or {}).get("code") or "")
    out["api_code"] = code
    if out["status"] == 429 or code in RATE_ERROR_CODES:
        out["rate_limited"] = True
        out["error"] = _scrub(f"TikTok rate limit hit (code "
                              f"{code or '?'}, HTTP {out['status']}): "
                              f"{(gerr or {}).get('message') or text[:120]}")
    elif out["status"] in (401, 403) or code in TOKEN_ERROR_CODES:
        out["token_invalid"] = True
        out["error"] = _scrub(f"TikTok rejected the access token "
                              f"(HTTP {out['status']}, code {code or '?'}): "
                              f"{(gerr or {}).get('message') or text[:160]}")
    else:
        out["error"] = _scrub(f"TikTok API error (HTTP {out['status']}, "
                              f"code {code or '?'}): "
                              f"{(gerr or {}).get('message') or text[:200]}")
    return out


def _api(transport, account: dict, method: str, path: str, *, query=None,
         json_body=None, allow_refresh_retry: bool = True) -> dict:
    """execute(): one API call with the automatic token-refresh ladder —
    an invalid/expired access token triggers ONE refresh + retry (the
    TZ-required auto-refresh). READS back off exponentially on rate
    limits; WRITES never auto-retry (a blind publish retry would
    double-post)."""
    method = method.upper()
    attempt = 0
    refreshed = False
    while True:
        parsed = _parse_api(transport.api_call(method, path, query=query,
                                               json_body=json_body))
        if parsed["token_invalid"] and allow_refresh_retry and not refreshed:
            refreshed = True
            res = _refresh_token(account,
                                 _cached_refresh(account["key"])
                                 or account["refresh_token"])
            if res.get("ok"):
                globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
                continue
            parsed["error"] = (f"TOKEN_REFRESH_FAILED: "
                               f"{_scrub(res.get('error', ''))} — the "
                               "access token is expired and the refresh "
                               "token refused to mint a new one; "
                               "re-authorize the account (Login Kit)")
            return parsed
        if not parsed["rate_limited"]:
            return parsed
        attempt += 1
        if method != "GET" or attempt > len(BACKOFF_S):
            return parsed
        delay = BACKOFF_S[attempt - 1]
        CTX.log("warn", f"TikTok rate limit — GET {str(path)[:50]} retry "
                        f"{attempt}/{len(BACKOFF_S)} in {delay:.0f}s")
        time.sleep(delay)


# ------------------------------------------------------------- publish ops
def _privacy_level(account: dict, asked: str) -> tuple[str, bool]:
    """SELF_ONLY enforcement for unaudited apps (per the TZ: without the
    audit every post lands in SELF_ONLY anyway — the connector states it
    loudly instead of surprising the tree)."""
    level = str(asked or "PUBLIC_TO_EVERYONE").strip().upper()
    if not account["app_audited"]:
        return "SELF_ONLY", True
    return (level if level in ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS",
                               "SELF_ONLY", "FOLLOWER_OF_CREATOR") else
            "PUBLIC_TO_EVERYONE"), False


def _op_publish_video(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    if not _init_ok(account["key"]):
        return False, _budget_exceeded("publish-init", account["key"],
                                       _int_cfg("init_per_minute",
                                                DEFAULT_INIT_PER_MIN))
    video_url = str(params.get("video_url") or "").strip()
    title = str(params.get("title") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not video_url or not title:
        return False, ("BAD_CONFIG: video_url and title are required "
                       "({text} carries the run draft)")
    if len(title) > VIDEO_TITLE_MAX:
        return False, (f"BAD_CONFIG: title is {len(title)} chars — the "
                       f"video caption limit is {VIDEO_TITLE_MAX}")
    privacy, forced = _privacy_level(
        account, str(params.get("privacy_level") or ""))
    body = {
        "post_info": {
            "title": title,
            "privacy_level": privacy,
            "disable_comment":
                str(params.get("disable_comment") or "") in ("1", "true", "yes"),
            "disable_duet":
                str(params.get("disable_duet") or "") in ("1", "true", "yes"),
            "disable_stitch":
                str(params.get("disable_stitch") or "") in ("1", "true", "yes"),
        },
        "source_info": {"source": "PULL_FROM_URL", "video_url": video_url},
    }
    parsed = _api(transport, account, "POST", "/v2/post/publish/video/init/",
                  json_body=body)
    if not parsed["ok"]:
        return False, parsed["error"]
    publish_id = str(((parsed.get("data") or {}).get("data") or {}).get(
        "publish_id") or (parsed.get("data") or {}).get("publish_id") or "")
    if not publish_id:
        return False, _scrub("init answered without a publish_id: "
                             f"{parsed['text'][:160]}")
    try:
        run_ctx.setdefault("vars", {})["tt"] = {
            "publish": {"publish_id": publish_id, "kind": "video",
                        "privacy": privacy, "account": account["key"]}}
    except Exception:  # noqa: BLE001
        pass
    _journal("publish_started", account=account["key"], kind="video",
             publish_id=publish_id[:64], privacy=privacy, forced=forced)
    _emit("custom.tiktok.post", {"account": account["key"], "kind": "video",
                                 "publish_id": publish_id[:64],
                                 "privacy": privacy, "forced_self_only": forced})
    warn = (" WARNING: app is unaudited — the post is FORCED to SELF_ONLY "
            "(invisible to everyone but the creator) until the app passes "
            "the TikTok audit." if forced else "")
    return True, (f"video publish accepted: {publish_id} "
                  f"(privacy {privacy}) — poll tt_publish_status{warn}")


def _op_publish_photo(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    if not _init_ok(account["key"]):
        return False, _budget_exceeded("publish-init", account["key"],
                                       _int_cfg("init_per_minute",
                                                DEFAULT_INIT_PER_MIN))
    images = params.get("photo_images") or params.get("image_urls")
    if isinstance(images, str):
        try:
            images = json.loads(images)
        except ValueError:
            images = None
    images = [str(u).strip() for u in (images or []) if str(u).strip()]
    if not images:
        return False, "BAD_CONFIG: photo_images (JSON list of public URLs) is required"
    if len(images) > PHOTO_IMAGES_MAX:
        return False, (f"BAD_CONFIG: {len(images)} images — TikTok accepts "
                       f"up to {PHOTO_IMAGES_MAX} per photo post")
    title = str(params.get("title") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    description = str(params.get("description") or title).strip()
    if len(title) > PHOTO_TITLE_MAX:
        return False, (f"BAD_CONFIG: title is {len(title)} chars — the "
                       f"photo post title limit is {PHOTO_TITLE_MAX}")
    if len(description) > PHOTO_DESC_MAX:
        return False, (f"BAD_CONFIG: description is {len(description)} "
                       f"chars — the limit is {PHOTO_DESC_MAX}")
    privacy, forced = _privacy_level(
        account, str(params.get("privacy_level") or ""))
    body = {
        "media_type": "PHOTO",
        "post_mode": "DIRECT_POST",
        "post_info": {
            "title": title or "Untitled",
            "description": description,
            "privacy_level": privacy,
            "disable_comment":
                str(params.get("disable_comment") or "") in ("1", "true", "yes"),
        },
        "source_info": {"source": "PULL_FROM_URL", "photo_images": images},
    }
    parsed = _api(transport, account, "POST", "/v2/post/publish/content/init/",
                  json_body=body)
    if not parsed["ok"]:
        return False, parsed["error"]
    publish_id = str(((parsed.get("data") or {}).get("data") or {}).get(
        "publish_id") or (parsed.get("data") or {}).get("publish_id") or "")
    if not publish_id:
        return False, _scrub("init answered without a publish_id: "
                             f"{parsed['text'][:160]}")
    try:
        run_ctx.setdefault("vars", {})["tt"] = {
            "publish": {"publish_id": publish_id, "kind": "photo",
                        "privacy": privacy, "account": account["key"]}}
    except Exception:  # noqa: BLE001
        pass
    _journal("publish_started", account=account["key"], kind="photo",
             publish_id=publish_id[:64], privacy=privacy, forced=forced)
    _emit("custom.tiktok.post", {"account": account["key"], "kind": "photo",
                                 "publish_id": publish_id[:64],
                                 "privacy": privacy, "forced_self_only": forced})
    warn = (" WARNING: app is unaudited — forced to SELF_ONLY until the "
            "app passes the TikTok audit." if forced else "")
    return True, (f"photo post accepted: {publish_id} (privacy {privacy})"
                  f" — poll tt_publish_status{warn}")


def _op_publish_status(params: dict, run_ctx: dict, account: dict,
                       transport) -> tuple[bool, str]:
    publish_id = str(params.get("publish_id") or "").strip()
    if not publish_id:
        return False, "BAD_CONFIG: publish_id is required"
    if not _status_ok(account["key"]):
        return False, _budget_exceeded("status", account["key"],
                                       _int_cfg("status_per_minute",
                                                DEFAULT_STATUS_PER_MIN))
    parsed = _api(transport, account, "POST",
                  "/v2/post/publish/status/fetch/",
                  json_body={"publish_id": publish_id})
    if not parsed["ok"]:
        return False, parsed["error"]
    data = (parsed.get("data") or {}).get("data") or {}
    status = str(data.get("status") or "")
    fail = str(data.get("fail_reason") or "")
    ids = data.get("publicaly_available_post_id") or []
    try:
        run_ctx.setdefault("vars", {})["tt"] = {"status": dict(data,
                                              publish_id=publish_id)}
    except Exception:  # noqa: BLE001
        pass
    if status == "FAILED":
        hint = {
            "spam_risk_too_many_posts":
                " — the account hit the ~15 posts/24h ceiling",
            "spam_risk_user_banned_from_posting":
                " — the account is banned from posting",
            "auth_removed": " — the creator removed the app's access",
            "video_pull_failed": " — TikTok could not download video_url",
            "photo_pull_failed": " — TikTok could not download a photo URL",
        }.get(fail, "")
        return False, (f"publish FAILED: {fail or 'unknown reason'}{hint}")
    extra = f", post ids: {', '.join(str(i) for i in ids[:3])}" if ids else ""
    return True, f"publish {publish_id[:40]}: {status or '?'}{extra}"


# ---------------------------------------------------------------- read ops
def _op_read_user(params, run_ctx, account, transport):
    if not _read_ok(account["key"]):
        return False, _budget_exceeded("read", account["key"],
                                       _int_cfg("read_per_minute",
                                                DEFAULT_READ_PER_MIN))
    fields = str(params.get("fields")
                 or "display_name,avatar_url,follower_count,following_count,"
                    "likes_count,video_count,is_verified").strip()
    parsed = _api(transport, account, "GET", "/v2/user/info/",
                  query={"fields": fields})
    if not parsed["ok"]:
        return False, parsed["error"]
    user = ((parsed.get("data") or {}).get("data") or {}).get("user") or {}
    try:
        run_ctx.setdefault("vars", {})["tt"] = {"user": user}
    except Exception:  # noqa: BLE001
        pass
    return True, (f"@{user.get('display_name', '?')}: "
                  f"{user.get('follower_count', '?')} followers, "
                  f"{user.get('video_count', '?')} videos")


def _op_read_videos(params, run_ctx, account, transport):
    if not _read_ok(account["key"]):
        return False, _budget_exceeded("read", account["key"],
                                       _int_cfg("read_per_minute",
                                                DEFAULT_READ_PER_MIN))
    fields = str(params.get("fields")
                 or "id,title,like_count,comment_count,share_count,"
                    "view_count,create_time").strip()
    video_ids = params.get("video_ids")
    if isinstance(video_ids, str):
        try:
            video_ids = json.loads(video_ids)
        except ValueError:
            video_ids = None
    video_ids = [str(v).strip() for v in (video_ids or []) if str(v).strip()]
    if video_ids:
        body = {"filters": {"video_ids": video_ids[:20]}}
        parsed = _api(transport, account, "POST", "/v2/video/query/",
                      query={"fields": fields}, json_body=body)
    else:
        try:
            count = max(1, min(20, int(params.get("count") or 10)))
        except (TypeError, ValueError):
            count = 10
        # the documented shape is POST /v2/video/list/ with a JSON body;
        # a defensive GET fallback covers builds that moved it
        parsed = _api(transport, account, "POST", "/v2/video/list/",
                      query={"fields": fields},
                      json_body={"cursor": 0, "count": count,
                                 "sequence": "RECENT"})
        if parsed["status"] == 405:
            parsed = _api(transport, account, "GET", "/v2/video/list/",
                          query={"fields": fields, "cursor": 0,
                                 "count": count, "sequence": "RECENT"})
    if not parsed["ok"]:
        return False, parsed["error"]
    node = parsed.get("data") or {}
    videos = ((node.get("data") or {}).get("videos")
              if isinstance(node.get("data"), dict) else None) \
        or (node.get("videos") if isinstance(node.get("videos"), list)
            else []) or []
    try:
        run_ctx.setdefault("vars", {})["tt"] = {"videos": videos}
    except Exception:  # noqa: BLE001
        pass
    top = ", ".join(f"{v.get('id')}:{v.get('view_count', '?')} views"
                    for v in videos[:3])
    return True, f"{len(videos)} video(s) read" + (f" — {top}" if top else "")


# ------------------------------------------------------------ social (CDP)
def _social_js(op: str, params: dict) -> tuple[str, str]:
    """Best-effort tiktok.com UI recipe per op: (url, js). Selectors ride
    TikTok's stable data-e2e hooks; when TikTok renames them the job
    returns DOM_NOT_FOUND honestly instead of pretending success."""
    if op in ("tt_like", "tt_unlike"):
        video_url = str(params.get("video_url") or "").strip()
        if not video_url:
            video_id = str(params.get("video_id") or "").strip()
            if not video_id:
                return "", "BAD_CONFIG: video_url or video_id is required"
            video_url = f"https://www.tiktok.com/@placeholder/video/{video_id}"
        want_on = op == "tt_like"
        state = "not-like-icon" if want_on else "like-icon"
        js = ("(function(){var el=document.querySelector("
              f"'[data-e2e=\"{state}\"]')"
              "||document.querySelector('[data-e2e=\"like-icon\"]')"
              "||document.querySelector('[data-e2e=\"not-like-icon\"]');"
              "if(!el)return 'DOM_NOT_FOUND';"
              "el.click();return 'clicked:'+el.getAttribute('data-e2e')})()")
        return video_url, js
    if op in ("tt_follow", "tt_unfollow"):
        profile_url = str(params.get("profile_url") or "").strip()
        if not profile_url:
            username = str(params.get("username") or "").strip().lstrip("@")
            if not username:
                return "", "BAD_CONFIG: profile_url or username is required"
            profile_url = f"https://www.tiktok.com/@{username}"
        want_follow = op == "tt_follow"
        state = "follow-button" if want_follow else "unfollow-button"
        js = ("(function(){var el=document.querySelector("
              f"'[data-e2e=\"{state}\"]');"
              "if(!el)return 'DOM_NOT_FOUND';"
              "el.click();return 'clicked:'+el.getAttribute('data-e2e')})()")
        return profile_url, js
    if op == "tt_comment":
        video_url = str(params.get("video_url") or "").strip()
        if not video_url:
            video_id = str(params.get("video_id") or "").strip()
            if not video_id:
                return "", "BAD_CONFIG: video_url or video_id is required"
            video_url = f"https://www.tiktok.com/@placeholder/video/{video_id}"
        text = str(params.get("text") or "").replace(
            "{text}", str((params.get("__run_ctx") or {}).get("llm_output")
                          or "")).strip()
        if not text:
            return "", "BAD_CONFIG: text is required ({text} carries the draft)"
        safe = text[:150].replace("\\", "\\\\").replace("'", "\\'")
        js = ("(function(){var box=document.querySelector("
              "'[data-e2e=\"comment-input\"]')"
              "||document.querySelector('div[contenteditable=\"true\"]');"
              "if(!box)return 'DOM_NOT_FOUND';"
              "box.focus();document.execCommand('insertText',false,"
              f"'{safe}');"
              "var btn=document.querySelector('[data-e2e=\"comment-send\"]');"
              "if(btn){btn.click();return 'clicked:comment-send'}"
              "var ev=new KeyboardEvent('keydown',{key:'Enter',code:'Enter',"
              "bubbles:true});box.dispatchEvent(ev);return 'entered-text'"
              "})()")
        return video_url, js
    return "", "BAD_CONFIG: unknown social op"


def _op_social(op: str, params: dict, run_ctx: dict, account: dict,
               transport) -> tuple[bool, str]:
    """Like / unlike / follow / unfollow / comment — dolphin ONLY (the
    official API has no such endpoints; the TZ forbids faking them in
    direct mode)."""
    if transport.kind != "dolphin":
        _journal("social_refused", account=account["key"], op=op)
        _emit("custom.tiktok.refused",
              {"code": "ACTION_REQUIRES_DOLPHIN", "op": op,
               "account": account["key"]})
        return False, (
            f"ACTION_REQUIRES_DOLPHIN: '{op}' has NO official TikTok API "
            "endpoint — switch account '" + account["key"] + "' to "
            "connection_mode=dolphin (a Dolphin Anty profile through the "
            "bridge performs it in the web UI from the profile's own "
            "IP/fingerprint)")
    job_params = dict(params)
    job_params["__run_ctx"] = run_ctx
    url, js = _social_js(op, job_params)
    if not url:
        return False, js  # carries the BAD_CONFIG message
    result = transport.page_job("eval", url, js, timeout_s=45)
    if not result.get("ok"):
        return False, result.get("error", "page job failed")
    value = str((result.get("result") or {}).get("value") or "")
    if "DOM_NOT_FOUND" in value:
        return False, ("SELECTOR_NOT_FOUND: TikTok's web UI no longer "
                       f"matches the known selector for '{op}' — the "
                       "connector refuses to fake success; verify the page "
                       "manually (tt_browser screenshot via the bridge) or "
                       "update the recipe")
    _journal("social_done", account=account["key"], op=op,
             result=value[:80], url=url[:120])
    return True, f"{op} done on {url[:80]} ({value[:60]})"


def _op_refresh_token(params, run_ctx, account, transport):
    res = _refresh_token(account, _cached_refresh(account["key"])
                         or account["refresh_token"])
    if not res.get("ok"):
        return False, res.get("error", "refresh failed")
    globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
    return True, (f"access token refreshed for account '{account['key']}' "
                  f"(~{round(int(res.get('expires_in', 86400)) / 3600)}h); "
                  "cached in the fs jail")


# ----------------------------------------------------------------- webhook
def _verify_sig(body: str, client_secret: str, sig_header: str,
                max_age_s: int) -> tuple[bool, str]:
    """TikTok-Signature: 't=<ts>,s=<hex>'; HMAC-SHA256(client_secret,
    '<ts>.<body>'). Returns (ok, reason)."""
    header = (sig_header or "").strip()
    if not header or not client_secret:
        return False, "missing signature or secret"
    ts, sig = "", ""
    for part in header.split(","):
        kv = part.strip().split("=", 1)
        if len(kv) != 2:
            continue
        if kv[0].strip() == "t":
            ts = kv[1].strip()
        elif kv[0].strip() == "s":
            sig = kv[1].strip()
    if not ts or not sig:
        return False, "signature header is not t=...,s=... shaped"
    try:
        ts_int = int(ts)
    except ValueError:
        return False, "signature timestamp is not numeric"
    if abs(time.time() - ts_int) > max_age_s:
        return False, f"signature older than {max_age_s}s (replay guard)"
    expected = hmac.new(client_secret.encode(),
                        f"{ts}.".encode() + body.encode(),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig.lower(), expected), ""


def _agent_event(payload: dict, account_id: str) -> list[dict]:
    """Canonical AgentEvent list from one TikTok webhook payload. Unknown
    shapes become type 'unknown' — the parser NEVER raises."""
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    ev = {"provider": "tiktok", "account_id": account_id,
          "event": str(payload.get("event") or "")[:60],
          "client_key": str(payload.get("client_key") or "")[:64],
          "user_openid": str(payload.get("user_openid") or "")[:64],
          "create_time": payload.get("create_time") or "",
          "verb": "", "actor_id": str(payload.get("user_openid") or "")[:64],
          "actor_name": "", "target_id": "", "text": "", "ts": now,
          "raw_excerpt": ""}
    raw_event = ev["event"]
    data = payload.get("data") if isinstance(payload.get("data"), dict) \
        else {}
    ev["target_id"] = str(data.get("video_openid")
                          or data.get("video_id") or "")[:64]
    ev["comment_id"] = str(data.get("comment_openid")
                           or data.get("comment_id") or "")[:64]
    ev["text"] = str(data.get("text") or data.get("comment_content")
                     or "")[:500]
    if not raw_event:
        ev["type"] = "unknown"
        ev["raw_excerpt"] = json.dumps(payload, ensure_ascii=False)[:400]
        return [ev]
    if raw_event == "validation":
        # answered by the bridge at registration time; nothing to do here
        ev["type"] = "validation"
        return [ev]
    if raw_event.startswith("video.publish.complete"):
        ev["type"] = "post.published"
    elif raw_event.startswith("video.publish.failed"):
        ev["type"] = "post.failed"
        ev["text"] = str(data.get("fail_reason")
                         or ev["text"])[:200]
    elif raw_event.startswith("comment"):
        ev["type"] = "comment.updated" if raw_event.endswith("update") \
            else "comment.removed" if raw_event.endswith("delete") \
            else "comment.created"
    elif raw_event.startswith("like"):
        ev["type"] = "reaction.added" if "add" in raw_event \
            else "reaction.removed"
    elif raw_event.startswith("follow"):
        ev["type"] = "follow.created"
    else:
        ev["type"] = "unknown"
        ev["raw_excerpt"] = json.dumps(payload, ensure_ascii=False)[:400]
    return [ev]


def _state_db():
    path = CTX.data_path(STATE_DB)
    return closing(sqlite3.connect(path, timeout=15))


def _rate_ok(max_per_hour: int) -> bool:
    bucket = time.strftime("%Y%m%d%H")
    with _state_db() as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS rate("
                    " key TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                    " PRIMARY KEY(key, bucket))")
        row = con.execute("SELECT count FROM rate WHERE key=? AND bucket=?",
                          ["webhook", bucket]).fetchone()
        used = int(row[0]) if row else 0
        if used >= max_per_hour:
            return False
        con.execute("INSERT INTO rate(key, bucket, count) VALUES(?,?,1) "
                    "ON CONFLICT(key, bucket) DO UPDATE SET count=count+1",
                    ["webhook", bucket])
    return True


def _dedupe_seen(body: str) -> bool:
    """TikTok delivers at-least-once — identical bodies inside the dedupe
    window are dropped (the hash includes nothing per-delivery)."""
    path = CTX.data_path("dedupe.jsonl")
    now = time.time()
    h = hashlib.sha256(body.encode()).hexdigest()
    rows, seen = [], False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for ln in fh:
                try:
                    ts, hh = ln.strip().split("|", 1)
                except ValueError:
                    continue
                if now - float(ts) < DEDUPE_H * 3600:
                    rows.append((ts, hh))
                    if hh == h:
                        seen = True
    except FileNotFoundError:
        pass
    if not seen:
        rows.append((str(now), h))
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for ts, hh in rows[-5000:]:
            fh.write(f"{ts}|{hh}\n")
    import pathlib
    pathlib.Path(tmp).replace(path)
    return seen


def _tasks_map() -> dict:
    """tt_tasks_json secret: {event_type: {agent_id, task_name?, tree}} —
    per-event routing into REAL kernel tasks."""
    raw = _secret("tt_tasks_json")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _submit_for_event(ev: dict, payload_json: str) -> None:
    mapping = _tasks_map().get(ev["type"])
    if not isinstance(mapping, dict):
        mapping = _tasks_map().get("*")
    if not isinstance(mapping, dict) or not isinstance(mapping.get("tree"), dict):
        return
    agent_id = mapping.get("agent_id") or _cfg("webhook_agent_id")
    try:
        agent_id = int(agent_id)
    except (TypeError, ValueError):
        return
    repl = {
        "{{event_json}}": payload_json[:8000],
        "{{event_type}}": ev["type"],
        "{{event_text}}": ev.get("text") or "",
        "{{event_actor}}": ev.get("actor_id") or "",
        "{{event_target}}": ev.get("target_id") or "",
        "{{account_id}}": ev.get("account_id") or "",
    }

    def walk(node):
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(x) for x in node]
        if isinstance(node, str):
            for k, v in repl.items():
                if k in node:
                    node = node.replace(k, v)
            return node
        return node

    tree = walk(mapping["tree"])
    name = str(mapping.get("task_name") or f"TikTok {ev['type']}")[:120]
    ok, detail = CTX.tasks_submit(agent_id, name, tree)
    _journal("task_trigger", event_type=ev["type"], ok=bool(ok),
             detail=str(detail)[:160])
    if not ok:
        CTX.log("warn", f"webhook task refused: {_scrub(detail)}")


def _max_per_hour() -> int:
    return _int_cfg("webhook_max_per_hour", DEFAULT_MAX_PER_HOUR, 1, 10000)


def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4: one TikTok webhook delivery. Fail-closed: no
    client_secret configured -> refused; bad/missing TikTok-Signature or a
    replayed timestamp -> refused + audited."""
    global CTX
    CTX = ctx
    body = str(event.get("raw_text") or "")
    sig = (event.get("headers") or {}).get("tiktok-signature", "")
    err, pool = _accounts()
    if err:
        _emit("custom.tiktok.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "tt_accounts_json missing or invalid"})
        raise ValueError("401 refused: no client secrets configured")
    secrets = [a["client_secret"] for a in pool.values()
               if a["client_secret"]]
    if not secrets:
        _emit("custom.tiktok.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "no account has client_secret set"})
        raise ValueError("401 refused: no client_secret configured — "
                         "webhook verification is fail-closed")
    max_age = _int_cfg("webhook_max_age_s", DEFAULT_MAX_AGE_S, 5, 86400)
    reasons = []
    verified = False
    for s in secrets:
        ok, reason = _verify_sig(body, s, sig, max_age)
        if ok:
            verified = True
            break
        reasons.append(reason)
    if not verified:
        _emit("custom.tiktok.webhook.rejected_bad_hmac",
              {"ip": event.get("ip"),
               "reason": reasons[0] if reasons else "bad signature"})
        ctx.log("warn", "tiktok webhook refused: TikTok-Signature mismatch "
                        f"({_scrub('; '.join(reasons))[:120]})")
        raise ValueError("401 refused: TikTok-Signature mismatch")
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    if str(payload.get("event") or "") == "validation":
        # the bridge answers the challenge at registration; a validation
        # event that still reached the door is a misconfiguration
        _journal("validation_at_door", ip=event.get("ip"))
        raise ValueError("400 refused: 'validation' events belong to the "
                         "bridge webhook door — point TikTok at the bridge "
                         "callback URL")
    # attribute by client_key
    matched_account = ""
    client_key = str(payload.get("client_key") or "").strip()
    for acc in pool.values():
        if acc["client_key"] and acc["client_key"] == client_key:
            matched_account = acc["key"]
            break
    if not _rate_ok(_max_per_hour()):
        _journal("rate_capped", ip=event.get("ip"))
        raise ValueError("webhook hourly cap reached — retry later")
    if _dedupe_seen(body):
        _journal("skipped_duplicate", account=matched_account)
        return
    events = _agent_event(payload, matched_account)
    payload_json = json.dumps(payload, ensure_ascii=False)[:8000]
    for ev in events:
        _journal("event", type=ev["type"], account=ev["account_id"],
                 event=ev["event"], actor=ev["actor_id"],
                 target=ev["target_id"], text=ev["text"][:160])
    _emit("custom.tiktok.event",
          {"count": len(events),
           "types": sorted({e["type"] for e in events}),
           "account": matched_account})
    for ev in events:
        _submit_for_event(ev, payload_json)


# --------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    err, pool = _accounts()
    state = _direct_limit_state(pool) if pool else {}
    ctx.log("info", "tiktok-connector loaded — Content Posting API, "
                    f"{len(pool)} account(s)"
                    + (f" ({sum(1 for a in pool.values() if a['connection_mode'] == 'dolphin')} "
                       "dolphin)" if pool else "")
                    + ("; direct-mode limit "
                       f"{state.get('limit')}/{state.get('count')} (policy "
                       f"{state.get('policy')})" if pool else "")
                    + ("" if not err else f"; {err}"))


def on_unload(ctx) -> None:
    _disconnect()
    ctx.log("info", "tiktok-connector unloaded — cached token dropped")


# ------------------------------------------------------------------- actions
def _run_op(op, params: dict, run_ctx: dict) -> tuple[bool, str]:
    account, transport, err = _connect(params)
    if err:
        return False, _scrub(err)
    try:
        return op(params, run_ctx, account, transport)
    finally:
        _disconnect()


def action_tt_publish_video(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_publish_video`: {account?, video_url, title, privacy_level?,
    disable_comment?/disable_duet?/disable_stitch?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_publish_video, params, run_ctx)


def action_tt_publish_photo(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_publish_photo`: {account?, photo_images, title?,
    description?, privacy_level?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_publish_photo, params, run_ctx)


def action_tt_publish_status(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_publish_status`: {account?, publish_id}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_publish_status, params, run_ctx)


def action_tt_read_user(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_read_user`: {account?, fields?} -> {tt.user}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_user, params, run_ctx)


def action_tt_read_videos(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_read_videos`: {account?, video_ids? (JSON list),
    count?, fields?} -> {tt.videos}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_videos, params, run_ctx)


def action_tt_like(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_like`: {account?, video_url|video_id} — dolphin only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(lambda p, rc, a, t: _op_social("tt_like", p, rc, a, t),
                   params, run_ctx)


def action_tt_unlike(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_unlike`: {account?, video_url|video_id} — dolphin only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(lambda p, rc, a, t: _op_social("tt_unlike", p, rc, a, t),
                   params, run_ctx)


def action_tt_follow(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_follow`: {account?, profile_url|username} — dolphin only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(lambda p, rc, a, t: _op_social("tt_follow", p, rc, a, t),
                   params, run_ctx)


def action_tt_unfollow(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_unfollow`: {account?, profile_url|username} — dolphin only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(lambda p, rc, a, t: _op_social("tt_unfollow", p, rc, a, t),
                   params, run_ctx)


def action_tt_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_comment`: {account?, video_url|video_id, text} — dolphin only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(lambda p, rc, a, t: _op_social("tt_comment", p, rc, a, t),
                   params, run_ctx)


def action_tt_refresh_token(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_refresh_token`: {account?} — force a refresh now."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_refresh_token, params, run_ctx)


def action_tt_accounts(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_accounts`: pool status — flags only, no secrets."""
    if CTX is None:
        return False, "plugin context is not initialized"
    err, pool = _accounts()
    if err:
        return False, err
    state = _direct_limit_state(pool)
    bridge_ok = None  # unknown until a dolphin account asks
    rows = []
    for acc in pool.values():
        row = {
            "account": acc["key"], "mode": acc["connection_mode"],
            "client_key": acc["client_key"],
            "token": bool(acc["access_token"]) or bool(_cached_token(acc["key"])[0]),
            "refresh": bool(acc["refresh_token"]) or bool(_cached_refresh(acc["key"])),
            "open_id": acc["open_id"],
            "app_audited": acc["app_audited"],
            "profile_id": acc["profile_id"],
        }
        if acc["connection_mode"] == "dolphin":
            if bridge_ok is None:
                probe = _http("GET", f"{_bridge_url()}/health")
                bridge_ok = bool(probe.get("ok")) or bool(probe.get("status"))
            row["bridge"] = "up" if bridge_ok else "DOWN"
        rows.append(row)
    try:
        run_ctx.setdefault("vars", {})["tt"] = {
            "accounts": rows,
            "direct": {k: state[k] for k in
                       ("count", "limit", "policy", "over_limit")}}
    except Exception:  # noqa: BLE001
        pass
    summary = (f"{len(rows)} account(s); direct {state['count']}/"
               f"{state['limit']} (policy {state['policy']}"
               + (", OVER LIMIT" if state["over_limit"] else "") + ")")
    lines = [f"- {r['account']}: mode={r['mode']}"
             + ("" if r["mode"] == "direct" else
                f", profile={r['profile_id'] or 'MISSING'}"
                + (f", bridge={r.get('bridge')}" if "bridge" in r else ""))
             + f", token={'yes' if r['token'] else 'NO'}"
             + f", refresh={'yes' if r['refresh'] else 'NO'}"
             + f", audited={'yes' if r['app_audited'] else 'NO (SELF_ONLY)'}"
             + f", open_id={r['open_id'] or '-'}"
             for r in rows]
    return True, summary + "\n" + "\n".join(lines)


def action_tt_events_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tt_events_tail`: {n?} -> {tt.events}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        n = max(1, min(100, int(params.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    rows = []
    try:
        with open(CTX.data_path(EVENTS_JOURNAL), "r", encoding="utf-8") as fh:
            for ln in fh:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except FileNotFoundError:
        rows = []
    rows = rows[-n:]
    try:
        run_ctx.setdefault("vars", {})["tt"] = {"events": rows}
    except Exception:  # noqa: BLE001
        pass
    lines = [f"{r.get('ts')} [{r.get('note')}] {r.get('type', '')}"
             f" {str(r.get('text', ''))[:60]}" for r in rows]
    return True, "\n".join(lines) or "no tiktok webhook events yet"


CTX = None
