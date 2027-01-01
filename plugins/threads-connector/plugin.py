# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — threads-connector: Meta Threads via the official Threads
API with a per-account transport switch (Plugin API 1.4).

Two connection modes, chosen PER ACCOUNT in the `th_accounts_json`
secret — never globally:
    direct   — plain HTTPS to graph.threads.net through ctx.http. Threads
               is Meta Graph family and EVERY endpoint lives on that one
               host (token exchange, container flow, reads, quota) — a
               prompt-injected tree cannot aim tokens anywhere else.
    dolphin  — the same operations routed through the local bridge sidecar
               (plugins/threads-connector/bridge/): the bridge resolves
               the account's Dolphin Anty profile and performs the call
               THROUGH THAT PROFILE'S PROXY (IP consistency). Pools live
               here.

Both transports implement the same connect / execute / disconnect seam.
Publishing follows the CONTAINER FLOW strictly: POST /me/threads
(TEXT|IMAGE|VIDEO|CAROUSEL) -> poll GET /{container-id} fields=status_code
until FINISHED -> POST /me/threads_publish (the error-9007 twin of the
instagram-connector discipline); publishing without FINISHED is refused
locally (CONTAINER_NOT_FINISHED), a stuck container ends in
CONTAINER_TIMEOUT.

Token lifecycle: the OAuth flow yields a short-lived token; the connector
exchanges it for a long-lived one (grant_type=th_exchange_token +
app_secret) and refreshes BEFORE expiry (grant_type=th_refresh_token) with
token_expires_at tracked (the exact marker connector-guard parses);
`th_refresh_token` forces it on demand; ONE forced refresh+retry happens
on invalid-token answers.

Quota honesty: NO hardcoded quota claims — `th_quota` reads the ACTUAL
/me/threads_publishing_limit response verbatim into {th.quota}. The only
local guard is th_daily_calls (default 2400), an honesty budget, not an
official ceiling; a WRITE refuses loudly on the first throttle (a blind
publish retry would double-post).

Inbound: webhooks are verified fail-closed against the account app_secret
(X-Hub-Signature-256), parsed into canonical AgentEvents (unknown payloads
become type "unknown" WITHOUT crashing) and can trigger REAL kernel tasks.
Tokens live only in the Fernet-encrypted secret (plus the fs-jail refresh
cache) and are scrubbed from every output; dolphin mode stores NO proxy
credentials. No plugin imports another plugin — composition happens in
trees; dolphin accounts use the dolphin-connector plugin (namespace
"threads") and the bridge sidecar shipped next to this file.
"""
import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
import urllib.parse
from contextlib import closing

CTX = None

HOST_THREADS = "graph.threads.net"           # the ONLY Threads API host
DEFAULT_VERSION = "v1.0"                     # current per Meta changelog
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8083"
EVENTS_JOURNAL = "events.jsonl"
STATE_DB = "state.db"
AUDIT_FILE = "audit.jsonl"
AUDIT_STAMP = "tarelgo:threads-connector:v1"
AUDIT_LINE_CAP = 2000
JOURNAL_LINE_CAP = 3000
DEDUPE_H = 1                                 # identical-body window (hours)
DEFAULT_MAX_PER_HOUR = 60
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)             # exponential ladder, READS only
RATE_ERROR_CODES = {4, 17, 32, 613}          # Graph API throttle codes
TOKEN_ERROR_CODES = {190, 102, 463, 467}     # Graph OAuth/token error codes
MAX_ACCOUNTS = 50
DEFAULT_DAILY_CALLS = 2400                   # honesty budget, NOT official
DEFAULT_POLL_S = 10
DEFAULT_POLL_TIMEOUT_S = 300
TOKEN_MARGIN_S = 3 * 86400                   # refresh 3 days before expiry
DEFAULT_TOKEN_TTL_S = 60 * 86400             # long-lived tokens last ~60 days
CAROUSEL_MIN, CAROUSEL_MAX = 2, 10           # items per carousel
VIDEO_URL_EXT = (".mp4", ".mov", ".webm", ".m4v")
RATE_LOCK = threading.Lock()               # serializes the fs-jail counters
THREADS_FIELDS = ("id,text,media_type,media_product_type,permalink,timestamp,"
                  "username,thumbnail_url")
PROFILE_FIELDS = ("id,username,threads_profile_picture_url,threads_biography")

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

def _version() -> str:
    v = _cfg("th_api_version", DEFAULT_VERSION)
    return v if v.startswith("v") else f"v{v}"

def _bridge_url() -> str:
    base = _cfg("th_bridge_url", DEFAULT_BRIDGE_URL).rstrip("/")
    return base if base.startswith(("http://", "https://")) else "http://" + base

def _int_cfg(key: str, default: int, lo: int = 1, hi: int = 1_000_000) -> int:
    try:
        return max(lo, min(hi, int(float(_cfg(key, str(default))))))
    except (TypeError, ValueError):
        return default

def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — tests patch this; prod goes through ctx.http."""
    return CTX.http(method, url, headers=headers or {}, body=body, timeout=15.0)

def _tokens() -> list[str]:
    """Every credential that must never appear in an output string."""
    out = []
    for acc in (_accounts()[1] or {}).values():
        for key in ("access_token", "app_secret"):
            val = str((acc or {}).get(key) or "")
            if val:
                out.append(val)
    bridge = _secret("th_bridge_token")
    if bridge:
        out.append(bridge)
    return out + _cached_tokens()

def _scrub(text: str) -> str:
    out = str(text)
    for tok in _tokens():
        if tok:
            out = out.replace(tok, "***")
    return out[:400]

# -------------------------------------------------------------- accounts
def _accounts() -> tuple[str, dict]:
    """(error, pool) - the admin-edited th_accounts_json secret (see README)."""
    raw = _secret("th_accounts_json")
    if not raw:
        return ("BAD_CONFIG: no th_accounts_json secret — fill the account pool on "
                "the Plugins page (see the plugin README for the JSON shape)", {})
    try:
        data = json.loads(raw)
    except ValueError:
        return ("BAD_CONFIG: th_accounts_json is not valid JSON", {})
    if not isinstance(data, dict) or not data:
        return ("BAD_CONFIG: th_accounts_json must be a non-empty object of account "
                "entries", {})
    pool = {}
    for key, val in list(data.items())[:MAX_ACCOUNTS]:
        if not isinstance(val, dict):
            continue
        acc = {"key": str(key)[:64],
               "connection_mode": str(val.get("connection_mode") or "direct").strip().lower(),
               "access_token": str(val.get("access_token") or "").strip(),
               "app_secret": str(val.get("app_secret") or "").strip(),
               "threads_user_id": str(val.get("threads_user_id") or "").strip(),
               "profile_id": str(val.get("profile_id") or "").strip()}
        if acc["connection_mode"] not in ("direct", "dolphin"):
            acc["connection_mode"] = "direct"
        pool[acc["key"]] = acc
    if not pool:
        return ("BAD_CONFIG: th_accounts_json has no valid account entries", {})
    return "", pool

def _pick_account(params: dict, pool: dict) -> tuple[dict, str]:
    asked = str(params.get("account") or "").strip()
    if asked:
        if asked not in pool:
            return {}, (f"BAD_CONFIG: account '{asked[:40]}' is not in "
                        "th_accounts_json — known: " + ", ".join(list(pool)[:10]))
        return pool[asked], ""
    return pool[next(iter(pool))], ""

def _direct_limit_state(pool: dict) -> dict:
    """(count, limit, policy) — one trusted direct account, pools to dolphin."""
    count = sum(1 for a in pool.values() if a["connection_mode"] == "direct")
    limit = _int_cfg("th_direct_accounts_limit", 1, 1, 1000)
    policy = _cfg("th_direct_mode_policy", "refuse").strip().lower()
    if policy not in ("refuse", "warn"):
        policy = "refuse"
    return {"count": count, "limit": limit, "policy": policy,
            "over_limit": count > limit}

# ------------------------------------------------------- token refresh cache
def _db(tokens: bool = False):
    """SQLite (WAL) inside the fs jail; tokens=True makes the cache table."""
    con = sqlite3.connect(CTX.data_path(STATE_DB), timeout=15)
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except Exception:  # noqa: BLE001 — WAL is an optimization, not a need
        pass
    if tokens:
        con.execute("CREATE TABLE IF NOT EXISTS tokens("
                    " key TEXT PRIMARY KEY, token TEXT, expires REAL)")
        con.commit()
    return closing(con)

def _cached_token(account_key: str) -> tuple[str, float]:
    """(token, expires_at) from the fs-jail refresh cache; '' when absent."""
    if CTX is None:
        return "", 0.0
    try:
        with _db(tokens=True) as con, con:
            row = con.execute("SELECT token, expires FROM tokens WHERE key=?",
                              [f"th:{account_key}"]).fetchone()
            if row:
                return str(row[0] or ""), float(row[1] or 0.0)
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass
    return "", 0.0

def _cached_tokens() -> list[str]:
    """All cached tokens, for scrubbing."""
    if CTX is None:
        return []
    try:
        with _db(tokens=True) as con, con:
            rows = con.execute("SELECT token FROM tokens").fetchall() or []
            return [str(r[0]) for r in rows if r and r[0]]
    except Exception:  # noqa: BLE001
        return []

def _store_cached_token(account_key: str, token: str, ttl_s: float) -> float:
    """Cache the refreshed token; returns the absolute expires timestamp."""
    expires = time.time() + max(60.0, float(ttl_s))
    if CTX is None or not token:
        return expires
    try:
        with _db(tokens=True) as con, con:
            con.execute("INSERT INTO tokens(key, token, expires) VALUES(?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET token=excluded.token,"
                        " expires=excluded.expires",
                        [f"th:{account_key}", token, expires])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass
    return expires

def _token_expires_iso(account_key: str) -> str:
    """ISO 8601 expiry of the cached token, '' when unknown."""
    _, expires = _cached_token(account_key)
    if not expires or expires <= 0:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expires))

def _effective_token(account: dict) -> str:
    """The freshest token: cache -> secret; inside the refresh margin it
    proactively refreshes once before use."""
    cached, expires = _cached_token(account["key"])
    if not cached:
        return account["access_token"]
    if expires > time.time() + TOKEN_MARGIN_S:
        return cached
    transport = (DirectTransport(account) if account["connection_mode"] == "direct"
                 else DolphinTransport(account))
    res = _token_refresh(transport, account, "refresh")
    if res.get("ok"):
        return str(res["token"])
    if CTX is not None:
        CTX.log("warn", f"proactive token refresh failed for '{account['key']}': "
                        f"{_scrub(res.get('error', ''))[:160]}")
    return cached if expires > time.time() else account["access_token"]

# ---------------------------------------------------------------- journal
def _journal(note: str, **fields) -> None:
    if CTX is None:
        return
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "note": note}
    line.update(fields)
    try:
        with open(CTX.data_path(EVENTS_JOURNAL), "a", encoding="utf-8") as fh:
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

def _audit(op: str, account: str, **fields) -> None:
    """State-changing ops append one stamped JSONL line (pack rule 9)."""
    if CTX is None:
        return
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "stamp": AUDIT_STAMP,
            "op": op, "account": account}
    line.update(fields)
    try:
        with open(CTX.data_path(AUDIT_FILE), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False)[:AUDIT_LINE_CAP] + "\n")
    except Exception:  # noqa: BLE001 — audit is best-effort, never fatal
        pass

# ------------------------------------------------------------- transports
class DirectTransport:
    """graph.threads.net through ctx.http — the fixed host, nothing else."""

    kind = "direct"

    def __init__(self, account: dict):
        self.account = account

    def graph_call(self, method: str, path: str, *, query=None,
                   form=None, json_body=None, token=None) -> dict:
        tok = token or globals().get("_ACTIVE_TOKEN", "")
        url = f"https://{HOST_THREADS}/{_version()}/{str(path).lstrip('/')}"
        params = dict(query or {})
        params.pop("access_token", None)      # token injected below, once
        if form is not None:
            form = dict(form)
            form.pop("access_token", None)
        if form is not None or json_body is None:
            params.setdefault("access_token", tok)
        url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {tok}"}
        body = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urllib.parse.urlencode(form)
        elif json_body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(json_body, ensure_ascii=False)
        return _http(method.upper(), url, headers=headers, body=body)

class DolphinTransport:
    """graph.threads.net THROUGH the account's Dolphin profile proxy —
    the loopback bridge does the proxied call (and CDP page jobs)."""

    kind = "dolphin"

    def __init__(self, account: dict):
        self.account = account

    def _bridge_post(self, endpoint: str, payload: dict) -> dict:
        headers = {"Content-Type": "application/json"}
        token = _secret("th_bridge_token")
        if token:
            headers["X-Bridge-Token"] = token
        return _http("POST", f"{_bridge_url()}{endpoint}", headers=headers,
                     body=json.dumps(payload, ensure_ascii=False))

    def graph_call(self, method: str, path: str, *, query=None,
                   form=None, json_body=None, token=None) -> dict:
        params = dict(query or {})
        if form is not None:
            params.update(form)
        if json_body is not None:
            params["__json__"] = json_body
        params["__token__"] = token or globals().get("_ACTIVE_TOKEN", "")
        resp = self._bridge_post("/graph", {
            "method": method.upper(), "path": str(path).lstrip("/"),
            "version": _version(), "params": params,
            "profile_id": self.account.get("profile_id")})
        if resp.get("error") and not resp.get("status"):
            return {"ok": False, "status": 0, "data": None, "text": "", "error": (
                "DOLPHIN_UNAVAILABLE: the Threads bridge sidecar is not reachable at "
                f"{_bridge_url()} — start it on the Dolphin Anty host: python "
                "bridge/main.py serve (see the plugin README)")}
        try:
            data = json.loads(resp.get("text") or "{}")
        except ValueError:
            data = {}
        if int(resp.get("status") or 0) == 401 or data.get("code") == "BRIDGE_AUTH":
            return {"ok": False, "status": resp.get("status"), "data": None, "text": "",
                    "error": ("DOLPHIN_UNAVAILABLE: bridge rejected the X-Bridge-Token "
                              "(set the same token in the th_bridge_token secret and "
                              "the TARELGO_BRIDGE_TOKEN env of the bridge)")}
        return {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
                "data": data, "text": str(resp.get("text") or ""), "error": ""}

def _connect(params: dict) -> tuple[dict, object, str]:
    """connect(): validate config, pick transport -> (account, transport, error)."""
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
            _emit("custom.threads.refused",
                  {"code": "DIRECT_MODE_LIMIT", "account": account["key"]})
            return {}, None, (f"DIRECT_MODE_LIMIT: {state['count']} accounts run in "
                              f"direct mode (limit {state['limit']}) — mass work without "
                              "browser isolation gets accounts blocked; switch the pool "
                              "to connection_mode=dolphin or raise "
                              "th_direct_accounts_limit deliberately")
        if not account["access_token"] and not _cached_token(account["key"])[0]:
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has no "
                              "access_token — a long-lived Threads token is required "
                              "(see th_refresh_token in the README)")
        if state["over_limit"]:
            CTX.log("warn", f"direct-mode over limit ({state['count']}/{state['limit']}) "
                            f"on account '{account['key']}' — policy=warn, proceeding")
        globals()["_ACTIVE_TOKEN"] = _effective_token(account)
        return account, DirectTransport(account), ""
    # dolphin mode
    if not account["profile_id"]:
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' is in dolphin mode "
                          "but has no profile_id — set the Dolphin Anty profile id "
                          "(dolphin_ensure_account_profile, namespace=threads)")
    globals()["_ACTIVE_TOKEN"] = _effective_token(account)
    return account, DolphinTransport(account), ""

def _disconnect() -> None:
    """disconnect(): HTTP is stateless — just drop the cached token."""
    globals()["_ACTIVE_TOKEN"] = ""

# --------------------------------------------------- graph call + backoff
def _counter(table: str, key: str, bucket: str, cap: int) -> tuple[int, bool]:
    """Read-and-increment a counter bucket; returns (used, allowed)."""
    with RATE_LOCK:
        with _db() as con, con:
            con.execute(f"CREATE TABLE IF NOT EXISTS {table}("
                        " key TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                        " PRIMARY KEY(key, bucket))")
            row = con.execute(f"SELECT count FROM {table} WHERE key=? AND bucket=?",
                              [key, bucket]).fetchone()
            used = int(row[0]) if row else 0
            allowed = used < cap
            if allowed:
                con.execute(f"INSERT INTO {table}(key, bucket, count) VALUES(?,?,1) "
                            "ON CONFLICT(key, bucket) DO UPDATE SET count=count+1",
                            [key, bucket])
    return used, allowed

def _daily_check(account_key: str) -> str:
    """Check-and-count the daily honesty budget; '' means may proceed."""
    if CTX is None:
        return ""
    cap = _int_cfg("th_daily_calls", DEFAULT_DAILY_CALLS)
    bucket = str(int(time.time() // 86400))
    try:
        if _counter("budgets", f"daily:{account_key}", bucket, cap)[1]:
            return ""
        return (f"RATE_BUDGET_EXCEEDED: the local daily-call budget for account "
                f"'{account_key}' is spent ({cap} connector-issued Graph calls / 24h) "
                "— Meta documents a 24h rolling API-call and publish window per "
                "app+account, so tune th_daily_calls to your app's actual numbers in "
                "the developer portal, or wait for the window to reset")
    except Exception:  # noqa: BLE001 — the guard never blocks on its own errors
        return ""

def _parse_graph(resp: dict) -> dict:
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "text": str(resp.get("text") or ""), "error": "",
           "rate_limited": False, "token_invalid": False, "code": 0, "subcode": 0}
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
    gerr = (out["data"] or {}).get("error") if isinstance(out["data"], dict) else None
    code = int((gerr or {}).get("code") or 0)
    subcode = int((gerr or {}).get("error_subcode") or 0)
    out["code"], out["subcode"] = code, subcode
    msg = str((gerr or {}).get("message") or out["text"][:160])
    if out["status"] == 429 or code in RATE_ERROR_CODES:
        out["rate_limited"] = True
        out["error"] = _scrub(f"Graph API rate limit hit (code {code or '?'}, "
                              f"HTTP {out['status']}): {msg}")
    elif out["status"] == 401 or code in TOKEN_ERROR_CODES:
        out["token_invalid"] = True
        out["error"] = _scrub(f"Graph API rejected the access token (HTTP "
                              f"{out['status']}, code {code or '?'}): {msg}")
    else:
        extra = f", subcode {subcode}" if subcode else ""
        out["error"] = _scrub(f"Graph API error (HTTP {out['status']}, code "
                              f"{code or '?'}{extra}): {msg}")
    return out

def _graph(transport, account: dict, method: str, path: str, *, query=None,
           form=None, json_body=None) -> dict:
    """execute(): ONE connector-issued Graph call, counted against the
    th_daily_calls honesty budget. READS back off on rate limits; WRITES
    refuse on the first throttle (no double-post retries). One forced
    refresh+retry on bad tokens."""
    method = method.upper()
    budget = _daily_check(account["key"])
    if budget:
        return {"ok": False, "status": 0, "data": None, "text": "", "error": budget,
                "rate_limited": False, "token_invalid": False, "code": 0, "subcode": 0}
    attempt = 0
    refreshed = False
    while True:
        parsed = _parse_graph(transport.graph_call(
            method, path, query=query, form=form, json_body=json_body))
        if parsed["token_invalid"] and not refreshed:
            refreshed = True
            res = _token_refresh(transport, account, "refresh")
            if not res.get("ok") and account["app_secret"]:
                res = _token_refresh(transport, account, "exchange")
            if res.get("ok"):
                globals()["_ACTIVE_TOKEN"] = str(res["token"])
                continue
            parsed["error"] = (f"TOKEN_REFRESH_FAILED: {_scrub(res.get('error', ''))} — "
                               "the token was refused and the exchange/refresh ladder "
                               "could not mint a new one; re-run the OAuth flow and use "
                               "th_refresh_token (mode exchange)")
            return parsed
        if not parsed["rate_limited"]:
            return parsed
        attempt += 1
        if method != "GET" or attempt > len(BACKOFF_S):
            if method != "GET":
                parsed["error"] = ("THROTTLED_WRITE_REFUSED: Meta throttled this write "
                                   "and the connector never auto-retries a publish — a "
                                   f"blind retry could double-post. {parsed['error']}")
            return parsed
        delay = BACKOFF_S[attempt - 1]
        CTX.log("warn", f"Graph rate limit — GET {str(path)[:60]} retry "
                        f"{attempt}/{len(BACKOFF_S)} in {delay:.0f}s")
        time.sleep(delay)

def _unwrap_row(data):
    """Unwrap the Graph envelope / bare-object / one-row-list shapes."""
    if isinstance(data, dict) and isinstance(data.get("data"), (dict, list)):
        data = data["data"]
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    return data if isinstance(data, dict) else {}

# ------------------------------------------------------ token lifecycle
def _token_refresh(transport, account: dict, mode: str) -> dict:
    """Short-lived -> long-lived exchange (grant_type=th_exchange_token,
    needs app_secret) or long-lived refresh (grant_type=th_refresh_token).
    The exchange runs on the SHORT-LIVED token pasted in the secret; the
    refresh prefers the cached one. Never raises; Meta errors surface
    verbatim-structured."""
    if mode == "exchange":
        if not account["app_secret"]:
            return {"ok": False, "error": ("BAD_CONFIG: the short->long exchange needs "
                                           "app_secret on the account entry "
                                           "(grant_type=th_exchange_token)")}
        tok = account["access_token"]
        if not tok:
            return {"ok": False, "error": (
                f"BAD_CONFIG: account '{account['key']}' has no access_token — paste "
                "the short-lived OAuth token into th_accounts_json, then run "
                "th_refresh_token with mode=exchange")}
        parsed = _parse_graph(transport.graph_call(
            "GET", "access_token",
            query={"grant_type": "th_exchange_token",
                   "client_secret": account["app_secret"]},
            token=tok))
    else:
        tok = _cached_token(account["key"])[0] or account["access_token"]
        if not tok:
            return {"ok": False, "error": (
                f"BAD_CONFIG: account '{account['key']}' has no access_token — run the "
                "OAuth flow first and paste the token into th_accounts_json")}
        parsed = _parse_graph(transport.graph_call(
            "GET", "refresh_access_token", query={"grant_type": "th_refresh_token"},
            token=tok))
    if not parsed["ok"]:
        return {"ok": False, "error": parsed["error"]}
    data = _unwrap_row(parsed.get("data"))
    token = str(data.get("access_token") or "").strip()
    if not token:
        return {"ok": False, "error": _scrub("token endpoint answered without an "
                                             f"access_token: {parsed['text'][:160]}")}
    ttl = float(data.get("expires_in") or DEFAULT_TOKEN_TTL_S)
    expires = _store_cached_token(account["key"], token, ttl)
    _journal("token_refreshed", account=account["key"], mode=mode,
             ttl_days=round(ttl / 86400, 1))
    _audit("token_refreshed", account["key"], mode=mode, ttl_days=round(ttl / 86400, 1))
    return {"ok": True, "token": token, "ttl_s": ttl, "expires": expires}

def _op_refresh_token(params, run_ctx, account, transport) -> tuple[bool, str]:
    """th_refresh_token: mode auto|exchange|refresh, tracks token_expires_at."""
    mode = str(params.get("mode") or "auto").strip().lower()
    if mode not in ("auto", "exchange", "refresh"):
        return False, ("BAD_CONFIG: mode must be auto, exchange or refresh (auto = "
                       "refresh, then the short->long exchange when app_secret is set)")
    res = _token_refresh(transport, account, "refresh" if mode == "auto" else mode)
    if not res.get("ok") and mode == "auto" and account["app_secret"]:
        res = _token_refresh(transport, account, "exchange")
    if not res.get("ok"):
        _emit("custom.threads.refused",
              {"code": "TOKEN_REFRESH_FAILED", "account": account["key"]})
        return False, _scrub(res.get("error", "token refresh failed"))
    ttl = float(res.get("ttl_s") or DEFAULT_TOKEN_TTL_S)
    iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(res.get("expires") or 0)))
    try:
        run_ctx.setdefault("vars", {})["th"] = {
            "token": {"account": account["key"], "mode": mode,
                      "ttl_days": round(ttl / 86400, 1), "token_expires_at": iso}}
    except Exception:  # noqa: BLE001
        pass
    globals()["_ACTIVE_TOKEN"] = str(res["token"])
    return True, (f"long-lived token cached for account '{account['key']}' "
                  f"(mode {mode}, ~{round(ttl / 86400, 1)} days), token_expires_at={iso}")

# -------------------------------------------------- container publish flow
def _container_error(parsed: dict) -> str:
    """Map container/publish errors to structured codes (9007 twin)."""
    if parsed.get("code") == 9007 or "not finished" in parsed.get("error", "").lower():
        return ("CONTAINER_NOT_FINISHED (9007): the container was published before "
                "processing finished — the connector always polls first, so this "
                "indicates an external call raced the connector; wait and retry")
    if 2207042 in (parsed.get("subcode"), parsed.get("code")):
        return ("PUBLISH_LIMIT_WINDOW: Meta refused the publish on the account's "
                "rolling window — read th_quota for the ACTUAL "
                "/me/threads_publishing_limit numbers")
    return ""

def _poll_container(transport, account: dict, container_id: str) -> str:
    """Poll GET /{container-id} until FINISHED; '' means ready."""
    interval = _int_cfg("th_container_poll_seconds", DEFAULT_POLL_S, 2, 120)
    timeout = _int_cfg("th_container_timeout_seconds", DEFAULT_POLL_TIMEOUT_S, 10, 86400)
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        parsed = _graph(transport, account, "GET", str(container_id),
                        query={"fields": "status_code,error_message"})
        if parsed["ok"]:
            data = _unwrap_row(parsed.get("data"))
            code = str(data.get("status_code") or "").upper()
            if code == "FINISHED":
                return ""
            if code == "ERROR":
                msg = str(data.get("error_message") or data.get("status") or "")[:200]
                return f"CONTAINER_FAILED: the container was rejected by Threads — {msg}"
            if code == "EXPIRED":
                return ("CONTAINER_EXPIRED: the container expired before it reached "
                        "FINISHED — create a new one")
            last = f"status_code={code or '?'}"
        elif parsed["error"].startswith(("RATE_BUDGET_EXCEEDED", "TOKEN_REFRESH_FAILED")):
            return parsed["error"]
        else:
            err = _container_error(parsed)
            if err:
                return err
            last = parsed["error"][:120]
        time.sleep(interval)
    return (f"CONTAINER_TIMEOUT: the container {str(container_id)[:40]} did not reach "
            f"FINISHED within {timeout}s (last: {last})")

def _build_container_params(params: dict) -> tuple[str, dict, list, str]:
    """Container params for /me/threads by implied media type: text ->
    TEXT, image_url -> IMAGE, video_url -> VIDEO, carousel_children ->
    CAROUSEL. Returns (media_type, form, child_urls, error)."""
    text = str(params.get("text") or "").replace(
        "{text}", str((params.get("__run_ctx") or {}).get("llm_output") or "")).strip()
    image_url = str(params.get("image_url") or "").strip()
    video_url = str(params.get("video_url") or "").strip()
    children = params.get("carousel_children")
    if isinstance(children, str):
        try:
            children = json.loads(children)
        except ValueError:
            children = None
    children = [str(u).strip() for u in (children or []) if str(u).strip()]
    kinds = [k for k in ("image_url", "video_url") if params.get(k)] \
        + (["carousel_children"] if children else [])
    if len(kinds) > 1:
        return "", {}, [], ("BAD_CONFIG: give exactly one of text, image_url, video_url "
                            "or carousel_children — mixing media kinds in one Threads "
                            "post is not supported")
    if children:
        if not (CAROUSEL_MIN <= len(children) <= CAROUSEL_MAX):
            return "", {}, [], (f"BAD_CONFIG: carousel_children must be a JSON list of "
                                f"{CAROUSEL_MIN}-{CAROUSEL_MAX} public media URLs")
        return "CAROUSEL", {"media_type": "CAROUSEL", "text": text}, children, ""
    if image_url:
        return "IMAGE", {"media_type": "IMAGE", "image_url": image_url, "text": text}, [], ""
    if video_url:
        return "VIDEO", {"media_type": "VIDEO", "video_url": video_url, "text": text}, [], ""
    if text:
        return "TEXT", {"media_type": "TEXT", "text": text}, [], ""
    return "", {}, [], ("BAD_CONFIG: one of text, image_url, video_url or "
                        "carousel_children is required ({text} carries the run draft)")

def _publish_flow(transport, account: dict, media_type: str, form: dict,
                  child_urls: list) -> tuple[dict, str]:
    """The strict container flow: create -> poll FINISHED -> publish."""
    if media_type == "CAROUSEL":
        ids = []
        for url in child_urls:
            mt = "VIDEO" if (urllib.parse.urlparse(url).path or "").lower().endswith(
                VIDEO_URL_EXT) else "IMAGE"
            child = _graph(transport, account, "POST", "me/threads",
                           form={"media_type": mt,
                                 "image_url" if mt == "IMAGE" else "video_url": url,
                                 "is_carousel_item": "true"})
            if not child["ok"]:
                return {}, f"carousel child container failed: {child['error'] or 'unknown error'}"
            cid = str(_unwrap_row(child.get("data")).get("id") or "").strip()
            if not cid:
                return {}, _scrub(f"carousel child answered without an id: {child['text'][:120]}")
            ids.append(cid)
        form["children"] = ",".join(ids)
    created = _graph(transport, account, "POST", "me/threads", form=form)
    if not created["ok"]:
        return {}, _container_error(created) or created["error"]
    container_id = str(_unwrap_row(created.get("data")).get("id") or "").strip()
    if not container_id:
        return {}, _scrub(f"container creation answered without an id: {created['text'][:120]}")
    err = _poll_container(transport, account, container_id)
    if err:
        return {}, err
    published = _graph(transport, account, "POST", "me/threads_publish",
                       form={"threads_id": container_id})
    if not published["ok"]:
        return {}, _container_error(published) or published["error"]
    post_id = str(_unwrap_row(published.get("data")).get("id") or "").strip()
    if not post_id:
        return {}, _scrub(f"threads_publish answered without an id: {published['text'][:120]}")
    return {"post_id": post_id, "container_id": container_id, "media_type": media_type}, ""

def _refuse_publish(account: dict, kind: str, err: str, target: str = "") -> tuple[bool, str]:
    _journal(f"{kind}_refused", account=account["key"], error=_scrub(err)[:160])
    _emit("custom.threads.refused", {"code": _scrub(err).split(":", 1)[0][:60],
                                     "account": account["key"], "target": target[:64]})
    return False, err

def _op_publish(params: dict, run_ctx: dict, account: dict, transport) -> tuple[bool, str]:
    params = dict(params)
    params["__run_ctx"] = run_ctx
    media_type, form, children, err = _build_container_params(params)
    if err:
        return False, err
    row, err = _publish_flow(transport, account, media_type, form, children)
    if err:
        return _refuse_publish(account, "publish", err)
    got = _graph(transport, account, "GET", row["post_id"],
                 query={"fields": "permalink,timestamp,username"})
    if got["ok"]:
        g = _unwrap_row(got.get("data"))
        row.update({"permalink": str(g.get("permalink") or ""),
                    "timestamp": g.get("timestamp") or "", "username": g.get("username") or ""})
    row["account"] = account["key"]
    try:
        run_ctx.setdefault("vars", {})["th"] = {"post": row}
    except Exception:  # noqa: BLE001
        pass
    _journal("published", account=account["key"], media_type=media_type,
             post_id=row["post_id"][:64])
    _audit("published", account["key"], media_type=media_type, post_id=row["post_id"][:64])
    _emit("custom.threads.post", {"account": account["key"], "media_type": media_type,
                                  "post_id": row["post_id"][:64]})
    detail = f"{media_type} published on account {account['key']}: {row['post_id']}"
    return True, detail + (f" — {row['permalink']}" if row.get("permalink") else "")

def _op_reply(params: dict, run_ctx: dict, account: dict, transport) -> tuple[bool, str]:
    """Reply flow: TEXT container with reply_to, same strict flow."""
    reply_to = str(params.get("reply_to") or "").strip()
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not reply_to or not text:
        return False, "BAD_CONFIG: reply_to (target thread id) and text are required"
    row, err = _publish_flow(transport, account, "TEXT",
                             {"media_type": "TEXT", "text": text, "reply_to_id": reply_to}, [])
    if err:
        return _refuse_publish(account, "reply", err, reply_to)
    row["reply_to"] = reply_to
    row["account"] = account["key"]
    try:
        run_ctx.setdefault("vars", {})["th"] = {"reply": row}
    except Exception:  # noqa: BLE001
        pass
    _journal("replied", account=account["key"], reply_to=reply_to[:64],
             post_id=row["post_id"][:64])
    _audit("replied", account["key"], reply_to=reply_to[:64], post_id=row["post_id"][:64])
    _emit("custom.threads.post", {"account": account["key"], "kind": "reply",
                                  "reply_to": reply_to[:64], "post_id": row["post_id"][:64]})
    return True, f"reply published on account {account['key']} to {reply_to[:40]}: {row['post_id']}"

# ------------------------------------------------------------- read ops
def _read_list(transport, account, path, params, run_ctx, key) -> tuple[bool, str]:
    """Shared GET for list edges; fields/limit/reverse pass through."""
    query = {"fields": str(params.get("fields") or THREADS_FIELDS).strip()}
    if params.get("limit"):
        try:
            query["limit"] = max(1, min(100, int(float(params["limit"]))))
        except (TypeError, ValueError):
            query["limit"] = 25
    rev = str(params.get("reverse") or "").strip().lower()
    if rev in ("1", "true", "yes", "0", "false", "no"):
        query["reverse"] = "true" if rev in ("1", "true", "yes") else "false"
    parsed = _graph(transport, account, "GET", path, query=query)
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = (parsed.get("data") or {}).get("data") or []
    if not isinstance(rows, list):
        rows = []
    try:
        run_ctx.setdefault("vars", {})["th"] = {key: rows}
    except Exception:  # noqa: BLE001
        pass
    return True, f"{len(rows)} row(s) read ({path} on {account['key']})"

def _op_read_profile(params, run_ctx, account, transport) -> tuple[bool, str]:
    parsed = _graph(transport, account, "GET", "me", query={"fields": PROFILE_FIELDS})
    if not parsed["ok"]:
        return False, parsed["error"]
    data = _unwrap_row(parsed.get("data"))
    try:
        run_ctx.setdefault("vars", {})["th"] = {"profile": data}
    except Exception:  # noqa: BLE001
        pass
    bio = str(data.get("threads_biography") or "")[:80]
    return True, (f"profile @{data.get('username', '?')} (id {str(data.get('id') or '?')[:24]})"
                  + (f" — {bio}" if bio else ""))

def _op_read_threads(params, run_ctx, account, transport) -> tuple[bool, str]:
    return _read_list(transport, account, "me/threads", params, run_ctx, "threads")

def _op_read_replies(params, run_ctx, account, transport) -> tuple[bool, str]:
    return _read_list(transport, account, "me/replies", params, run_ctx, "replies")

def _op_read_conversation(params, run_ctx, account, transport) -> tuple[bool, str]:
    media_id = str(params.get("media_id") or "").strip()
    if not media_id:
        return False, "BAD_CONFIG: media_id is required (the thread id to read)"
    return _read_list(transport, account, f"{media_id}/conversation", params,
                      run_ctx, "conversation")

def _op_hide(params, run_ctx, account, transport) -> tuple[bool, str]:
    reply_id = str(params.get("reply_id") or "").strip()
    if not reply_id:
        return False, "BAD_CONFIG: reply_id is required"
    hide = str(params.get("hide") or "true").strip().lower() in ("1", "true", "yes", "hide")
    parsed = _graph(transport, account, "POST", f"{reply_id}/manage",
                    form={"hide": "true" if hide else "false"})
    if not parsed["ok"]:
        return False, parsed["error"]
    note = "reply_hidden" if hide else "reply_unhidden"
    _journal(note, account=account["key"], reply_id=reply_id[:64])
    _audit(note, account["key"], reply_id=reply_id[:64])
    return True, f"reply {reply_id[:40]} {'hidden' if hide else 'unhidden'}"

def _op_quota(params, run_ctx, account, transport) -> tuple[bool, str]:
    """The ACTUAL /me/threads_publishing_limit response, echoed verbatim."""
    fields = str(params.get("fields") or "").strip()
    parsed = _graph(transport, account, "GET", "me/threads_publishing_limit",
                    query={"fields": fields} if fields else {})
    if not parsed["ok"]:
        return False, parsed["error"]
    data = _unwrap_row(parsed.get("data"))
    try:
        run_ctx.setdefault("vars", {})["th"] = {"quota": data}
    except Exception:  # noqa: BLE001
        pass
    pairs = ", ".join(f"{k}={data.get(k)}" for k in list(data)[:6])
    return True, ("Threads publishing quota (live response): "
                  + (pairs if pairs else f"empty object {json.dumps(data)[:120]}"))

# ----------------------------------------------------------------- webhook
def _verify_sig(body: str, app_secret: str, sig_header: str) -> bool:
    provided = (sig_header or "").strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:].strip()
    if not provided or not app_secret:
        return False
    expected = hmac.new(app_secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided.lower(), expected)

def _agent_event(payload: dict, account_id: str) -> list[dict]:
    """Canonical AgentEvents from one webhook payload; unknown shapes
    become type 'unknown'. The parser NEVER raises."""

    def unknown(base: dict, excerpt) -> dict:
        ev = dict(base)
        ev["type"] = "unknown"
        ev["raw_excerpt"] = json.dumps(excerpt, ensure_ascii=False)[:400]
        return ev

    events: list[dict] = []
    obj = str(payload.get("object") or "threads")
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        base = {"provider": "threads", "object": obj, "account_id": account_id,
                "entry_id": str(entry.get("id") or "")[:64], "field": "", "verb": "",
                "actor_id": "", "actor_name": "", "target_id": "", "text": "",
                "ts": now, "raw_excerpt": ""}
        changes = entry.get("changes")
        if not isinstance(changes, list) or not changes:
            events.append(unknown(base, entry))
            continue
        for change in changes:
            if not isinstance(change, dict):
                continue
            ev = dict(base)
            ev["field"] = str(change.get("field") or "")[:40]
            value = change.get("value")
            if not isinstance(value, dict):
                events.append(unknown(ev, change))
                continue
            ev["verb"] = str(value.get("verb") or "")[:24]
            frm = value.get("from") if isinstance(value.get("from"), dict) else {}
            ev["actor_id"] = str(frm.get("id") or value.get("from")
                                 or value.get("username") or "")[:64]
            ev["actor_name"] = str(value.get("username") or frm.get("username") or "")[:80]
            ev["text"] = str(value.get("text") or "")[:500]
            ev["target_id"] = str(value.get("media_id") or value.get("post_id")
                                  or value.get("id") or base["entry_id"])[:64]
            field = ev["field"].lower()
            kind = ("mention.created" if "mention" in field else
                    "reply.created" if "comment" in field or "reply" in field else
                    "post.created" if "post" in field else "unknown")
            if kind == "unknown":
                events.append(unknown(ev, value))
            else:
                ev["type"] = kind
                events.append(ev)
    return events

def _rate_ok(max_per_hour: int) -> bool:
    return _counter("rate", "webhook", time.strftime("%Y%m%d%H"), max_per_hour)[1]

def _dedupe_seen(body: str) -> bool:
    """Meta delivers at-least-once — identical bodies are dropped."""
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
                    seen = seen or hh == h
    except FileNotFoundError:
        pass
    if not seen:
        rows.append((str(now), h))
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        for ts, hh in rows[-5000:]:
            fh.write(f"{ts}|{hh}\n")
    os.replace(tmp, path)
    return seen

def _tasks_map() -> dict:
    """th_tasks_json secret: {event_type: {agent_id, task_name?, tree}}."""
    raw = _secret("th_tasks_json")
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
    try:
        agent_id = int(mapping.get("agent_id") or _cfg("th_webhook_agent_id"))
    except (TypeError, ValueError):
        return
    repl = {"{{event_json}}": payload_json[:8000], "{{event_type}}": ev["type"],
            "{{event_text}}": ev.get("text") or "", "{{event_actor}}": ev.get("actor_id") or "",
            "{{event_target}}": ev.get("target_id") or "",
            "{{account_id}}": ev.get("account_id") or ""}

    def walk(node):
        if isinstance(node, dict):
            return {k: walk(v) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(x) for x in node]
        if isinstance(node, str):
            for k, v in repl.items():
                node = node.replace(k, v)
            return node
        return node

    tree = walk(mapping["tree"])
    name = str(mapping.get("task_name") or f"Threads {ev['type']}")[:120]
    ok, detail = CTX.tasks_submit(agent_id, name, tree)
    _journal("task_trigger", event_type=ev["type"], ok=bool(ok), detail=str(detail)[:160])
    _audit("task_trigger", str(ev.get("account_id") or ""), event_type=ev["type"], ok=bool(ok))
    if not ok:
        CTX.log("warn", f"webhook task refused: {_scrub(detail)}")

def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4: one Threads webhook delivery. Fail-closed: no
    app_secret -> rejected_no_secret; bad signature -> rejected_bad_hmac."""
    global CTX
    CTX = ctx
    body = str(event.get("raw_text") or "")
    sig = (event.get("headers") or {}).get("x-hub-signature-256", "")
    err, pool = _accounts()
    if err or not any(a["app_secret"] for a in pool.values()):
        _emit("custom.threads.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "th_accounts_json missing/invalid or no app_secret configured"})
        raise ValueError("401 refused: no app_secret configured — webhook verification "
                         "is fail-closed")
    if not any(_verify_sig(body, a["app_secret"], sig) for a in pool.values()):
        _emit("custom.threads.webhook.rejected_bad_hmac",
              {"ip": event.get("ip"), "reason": "bad or missing signature"})
        ctx.log("warn", "threads webhook refused: X-Hub-Signature-256 mismatch")
        raise ValueError("401 refused: X-Hub-Signature-256 mismatch")
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    # match the entry id to an account threads_user_id for attribution
    entry_ids = [str((e or {}).get("id") or "") for e in (payload.get("entry") or [])
                 if isinstance(e, dict)]
    matched = next((a["key"] for a in pool.values()
                    if a["threads_user_id"] and a["threads_user_id"] in entry_ids), "")
    cap = _int_cfg("th_webhook_max_per_hour", DEFAULT_MAX_PER_HOUR, 1, 10000)
    if not _rate_ok(cap):
        _journal("rate_capped", ip=event.get("ip"))
        raise ValueError("webhook hourly cap reached — retry later")
    if _dedupe_seen(body):
        _journal("skipped_duplicate", account=matched)
        return
    events = _agent_event(payload, matched)
    payload_json = json.dumps(payload, ensure_ascii=False)[:8000]
    for ev in events:
        _journal("event", type=ev["type"], account=ev["account_id"], field=ev["field"],
                 actor=ev["actor_id"], target=ev["target_id"], text=ev["text"][:160])
    _emit("custom.threads.event", {"count": len(events),
                                   "types": sorted({e["type"] for e in events}),
                                   "account": matched})
    for ev in events:
        _submit_for_event(ev, payload_json)

# --------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    err, pool = _accounts()
    state = _direct_limit_state(pool) if pool else {}
    dolphin = sum(1 for a in pool.values() if a["connection_mode"] == "dolphin")
    ctx.log("info", f"threads-connector loaded — Threads API {_version()} on "
                    f"{HOST_THREADS}, {len(pool)} account(s)"
                    + (f" ({dolphin} dolphin)" if pool else "")
                    + (f"; direct-mode limit {state.get('limit')}/{state.get('count')} "
                       f"(policy {state.get('policy')})" if pool else "")
                    + ("" if not err else f"; {err}"))

def on_unload(ctx) -> None:
    _disconnect()
    ctx.log("info", "threads-connector unloaded — cached token dropped")

# ------------------------------------------------------------------- actions
def _run_op(op, params: dict, run_ctx: dict) -> tuple[bool, str]:
    account, transport, err = _connect(params)
    if err:
        return False, _scrub(err)
    try:
        return op(params, run_ctx, account, transport)
    finally:
        _disconnect()

def action_th_publish(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_publish`: {account?, text|image_url|video_url|carousel_children}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_publish, params, run_ctx)

def action_th_reply(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_reply`: {account?, reply_to, text} -> {th.reply}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_reply, params, run_ctx)

def action_th_read_profile(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_read_profile`: {account?} -> {th.profile}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_profile, params, run_ctx)

def action_th_read_threads(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_read_threads`: {account?, fields?, limit?} -> {th.threads}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_threads, params, run_ctx)

def action_th_read_replies(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_read_replies`: {account?, fields?, limit?, reverse?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_replies, params, run_ctx)

def action_th_read_conversation(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_read_conversation`: {media_id, fields?, limit?, account?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_conversation, params, run_ctx)

def action_th_hide(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_hide`: {reply_id, hide?=true, account?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_hide, params, run_ctx)

def action_th_quota(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_quota`: {account?, fields?} -> {th.quota} (live)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_quota, params, run_ctx)

def action_th_refresh_token(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_refresh_token`: {account?, mode?=auto|exchange|refresh}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_refresh_token, params, run_ctx)

def action_th_accounts(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_accounts`: pool status — flags, never token values."""
    if CTX is None:
        return False, "plugin context is not initialized"
    err, pool = _accounts()
    if err:
        return False, err
    state = _direct_limit_state(pool)
    bridge_ok = None  # unknown until a dolphin account asks
    rows = []
    for acc in pool.values():
        iso = _token_expires_iso(acc["key"])
        row = {"account": acc["key"], "mode": acc["connection_mode"],
               "token": bool(acc["access_token"]) or bool(iso),
               "token_cached": bool(iso), "token_expires_at": iso,
               "threads_user_id": acc["threads_user_id"],
               "app_secret": bool(acc["app_secret"]), "profile_id": acc["profile_id"]}
        if acc["connection_mode"] == "dolphin":
            if bridge_ok is None:
                probe = _http("GET", f"{_bridge_url()}/health")
                bridge_ok = bool(probe.get("ok")) or bool(probe.get("status"))
            row["bridge"] = "up" if bridge_ok else "DOWN"
        rows.append(row)
    try:
        run_ctx.setdefault("vars", {})["th"] = {
            "accounts": rows,
            "direct": {k: state[k] for k in ("count", "limit", "policy", "over_limit")}}
    except Exception:  # noqa: BLE001
        pass
    summary = (f"{len(rows)} account(s); direct {state['count']}/{state['limit']} "
               f"(policy {state['policy']}"
               + (", OVER LIMIT" if state["over_limit"] else "") + ")")
    lines = [f"- {r['account']}: mode={r['mode']}"
             + ("" if r["mode"] == "direct" else
                f", profile={r['profile_id'] or 'MISSING'}"
                + (f", bridge={r.get('bridge')}" if "bridge" in r else ""))
             + f", token={'yes' if r['token'] else 'NO'}"
             + f", app_secret={'yes' if r['app_secret'] else 'no'}"
             + f", threads_user_id={r['threads_user_id'] or '-'}"
             + (f", token_expires_at={r['token_expires_at']}"
                if r["token_expires_at"] else ", token_expires_at=unknown")
             for r in rows]
    return True, summary + "\n" + "\n".join(lines)

def action_th_events_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `th_events_tail`: {n?} -> {th.events}."""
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
        run_ctx.setdefault("vars", {})["th"] = {"events": rows}
    except Exception:  # noqa: BLE001
        pass
    lines = [f"{r.get('ts')} [{r.get('note')}] {r.get('type', '')}"
             f" {str(r.get('text', ''))[:60]}" for r in rows]
    return True, "\n".join(lines) or "no threads webhook events yet"

