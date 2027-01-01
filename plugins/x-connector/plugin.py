# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — x-connector: X (Twitter) via the official OAuth 2.0 APIs
with a per-account engine switch (Plugin API 1.4).

    direct/api — plain HTTPS to api.x.com (API v2) and upload.twitter.com
               (v1.1 chunked media) through ctx.http. An action whose
               OAuth scope the account does not carry is refused with
               ACTION_SCOPE_MISSING — the connector never fakes success
               against a tier that cannot perform it.
    dolphin    — the same operations routed through the local bridge
               sidecar: proxied API calls THROUGH THE DOLPHIN PROFILE'S
               PROXY (IP consistency) and CDP page jobs over
               x.com/twitter.com with data-testid anchors. Binary media
               APPEND chunks always ride the bridge — the kernel
               transport carries text only.

Both transports implement the same connect / execute / disconnect seam.

Tokens: OAuth 2.0 Authorization Code with PKCE; access tokens are short-
lived (the response's expires_in is the truth, about 2 h) and are
refreshed AUTOMATICALLY (fs-jail cache + ONE forced refresh+retry on a
401); token_expires_at feeds the connector-guard expiry horizon.

Tier honesty: X publishes no single stable numeric ceiling, so the
connector runs LOCAL budget guards (x_post_per_24h, x_monthly_posts,
x_read_per_15m) with honest tips — set them to YOUR tier's numbers from
the developer portal; the guards only stop a trail BEFORE X does. A
platform 429 on a WRITE is refused loudly and NEVER auto-retried (a
blind publish retry would double-post).

Webhooks (honest): the Account Activity API is enterprise-only and most
users never enable it. The ingest door stays fail-closed anyway:
X-Twitter-Webhooks-Signature (base64 HMAC-SHA256 of the raw body with
the account app_secret) is verified, the CRC GET challenge is answered
by the bridge, unknown payloads are journalled as unknown — never fatal.

NOTE: `x_post` belongs to x-publisher and `x_comment` to x-commenter —
this connector does NOT redeclare those names (duplicate actions cannot
be enabled together); its own names are collision-free.
"""
import base64
import datetime
import hashlib
import hmac
import json
import re
import sqlite3
import time
import urllib.parse
from contextlib import closing

CTX = None

API_HOST = "api.x.com"                # OAuth 2.0 + API v2 (current host)
LEGACY_API_HOST = "api.twitter.com"   # legacy alias (media metadata)
UPLOAD_HOST = "upload.twitter.com"    # v1.1 chunked media upload
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8084"
EVENTS_JOURNAL = "events.jsonl"
STATE_DB = "state.db"
JOURNAL_LINE_CAP = 3000
AUDIT_FILE = "audit.jsonl"
AUDIT_LINE_CAP = 2000
AUDIT_STAMP = "tarelgo:x-connector:v1"
DEDUPE_H = 1                              # identical-body window (hours)
DEFAULT_MAX_PER_HOUR = 60
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)          # exponential ladder, READS only
MAX_ACCOUNTS = 50
TOKEN_MARGIN_S = 600                      # refresh 10 min before expiry
ACCESS_TOKEN_TTL_S = 7200                 # X OAuth2 tokens live ~2 h
INTERACTION_PERIOD_S = 900                # 15-minute bucket
TEXT_LIMIT = 280                          # weighted limit per tweet
MEDIA_MAX_BYTES = 512 * 1024 * 1024       # INIT total_bytes ceiling
MEDIA_B64_CHUNK_BYTES = 5 * 1024 * 1024   # one APPEND chunk, official cap
MEDIA_STATUS_TRIES = 12                   # STATUS poll attempts (video)
RATE_HEADER_KEYS = ("x-rate-limit-limit", "x-rate-limit-remaining",
                    "x-rate-limit-reset")
# The scope each action needs on the OAuth 2.0 app: checked against the
# account's declared `scopes` when present, and against the API's own
# 403 scope refusal at runtime.
SCOPE_REQUIRED = {
    "x_publish": ("tweet.write",), "x_reply": ("tweet.write",),
    "x_delete_post": ("tweet.write",), "x_retweet": ("tweet.write",),
    "x_unretweet": ("tweet.write",), "x_like": ("like.write",),
    "x_unlike": ("like.write",), "x_follow": ("follows.write",),
    "x_unfollow": ("follows.write",), "x_read_user": ("users.read",),
    "x_read_mentions": ("tweet.read", "users.read"),
    "x_metrics": ("tweet.read",),
}
POST_OPS = ("x_publish", "x_reply")       # consume the post budgets
INTERACTION_OPS = ("x_delete_post", "x_like", "x_unlike", "x_retweet",
                   "x_unretweet", "x_follow", "x_unfollow", "x_read_user",
                   "x_read_mentions", "x_metrics", "x_media_upload")
_URL_RE = re.compile(r"https?://\S+")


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
    base = _cfg("x_bridge_url", DEFAULT_BRIDGE_URL).rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    return base


def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — tests patch this; production goes through
    ctx.http (host allowlist enforced by the kernel)."""
    return CTX.http(method, url, headers=headers or {}, body=body,
                    timeout=15.0)


def _iso_z(epoch: float) -> str:
    """Exact connector-guard marker format: YYYY-MM-DDTHH:MM:SSZ (UTC)."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _tokens() -> list[str]:
    """Every credential that must never appear in an output string."""
    out = []
    for acc in (_accounts()[1] or {}).values():
        out.extend(str(acc[k]) for k in ("access_token", "refresh_token",
                                         "client_secret", "app_secret")
                   if str(acc.get(k) or ""))
    bridge = _secret("x_bridge_token")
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
    """(error, pool) — the admin-edited x_accounts_json secret:
    {key: {access_token, refresh_token, client_id, client_secret,
           user_id?, username?, connection_mode: direct|dolphin,
           profile_id?, app_secret? (webhook only), scopes?}}."""
    raw = _secret("x_accounts_json")
    if not raw:
        return ("BAD_CONFIG: no x_accounts_json secret — fill the account "
                "pool on the Plugins page (see the plugin README)", {})
    try:
        data = json.loads(raw)
    except ValueError:
        return ("BAD_CONFIG: x_accounts_json is not valid JSON", {})
    if not isinstance(data, dict) or not data:
        return ("BAD_CONFIG: x_accounts_json must be a non-empty object "
                "of account entries", {})
    pool = {}
    for key, val in list(data.items())[:MAX_ACCOUNTS]:
        if not isinstance(val, dict):
            continue
        mode = str(val.get("connection_mode") or "direct").strip().lower()
        if mode == "direct":
            mode = "api"        # "direct" is accepted as the api engine
        scopes = val.get("scopes") or ""
        if isinstance(scopes, (list, tuple)):
            scopes = " ".join(str(s) for s in scopes)
        pool[str(key)[:64]] = {
            "key": str(key)[:64], "connection_mode": mode,
            "access_token": str(val.get("access_token") or "").strip(),
            "refresh_token": str(val.get("refresh_token") or "").strip(),
            "client_id": str(val.get("client_id") or "").strip(),
            "client_secret": str(val.get("client_secret") or "").strip(),
            "user_id": str(val.get("user_id") or "").strip(),
            "username":
                str(val.get("username") or "").strip().lstrip("@"),
            "profile_id": str(val.get("profile_id") or "").strip(),
            "app_secret": str(val.get("app_secret") or "").strip(),
            "scopes": " ".join(str(scopes).split()).lower(),
        }
    if not pool:
        return ("BAD_CONFIG: x_accounts_json has no valid account entries",
                {})
    return "", pool


def _pick_account(params: dict, pool: dict) -> tuple[dict, str]:
    asked = str(params.get("account") or "").strip()
    if asked:
        if asked not in pool:
            return {}, (f"BAD_CONFIG: account '{asked[:40]}' is not in "
                        "x_accounts_json — known: "
                        + ", ".join(list(pool)[:10]))
        return pool[asked], ""
    return pool[next(iter(pool))], ""


def _direct_limit_state(pool: dict) -> dict:
    """(count of api accounts, limit, policy) — the built-in rule that
    keeps 'api' for ONE trusted account and pushes pools to dolphin."""
    count = sum(1 for a in pool.values() if a["connection_mode"] == "api")
    policy = _cfg("x_direct_mode_policy", "refuse").strip().lower()
    if policy not in ("refuse", "warn"):
        policy = "refuse"
    limit = _int_cfg("x_direct_accounts_limit", 1, 1, 1000)
    return {"count": count, "limit": limit, "policy": policy,
            "over_limit": count > limit}


# ------------------------------------------------------- token refresh cache
def _token_row(account_key: str) -> tuple[str, float, str]:
    """(token, expires_at, refresh_token) from the fs-jail cache."""
    if CTX is None:
        return "", 0.0, ""
    try:
        with closing(sqlite3.connect(CTX.data_path(STATE_DB),
                                     timeout=15)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL,"
                        " refresh TEXT DEFAULT '')")
            row = con.execute("SELECT token, expires, refresh FROM tokens "
                              "WHERE key=?", [f"x:{account_key}"]).fetchone()
            if row:
                return (str(row[0] or ""), float(row[1] or 0),
                        str(row[2] or ""))
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass
    return "", 0.0, ""


def _cached_token(account_key: str) -> tuple[str, float]:
    token, expires, _ = _token_row(account_key)
    return (token, expires) if expires > time.time() + TOKEN_MARGIN_S \
        else ("", 0.0)


def _cached_refresh(account_key: str) -> str:
    return _token_row(account_key)[2]


def _token_expiry_iso(account_key: str) -> str:
    expires = _token_row(account_key)[1]
    return _iso_z(expires) if expires > 0 else ""


def _store_cached_token(account_key: str, token: str, refresh: str,
                        ttl_s: float) -> None:
    if CTX is None or not token:
        return
    try:
        with closing(sqlite3.connect(CTX.data_path(STATE_DB),
                                     timeout=15)) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL,"
                        " refresh TEXT DEFAULT '')")
            con.execute("INSERT INTO tokens(key, token, expires, refresh) "
                        "VALUES(?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                        "token=excluded.token, expires=excluded.expires, "
                        "refresh=CASE WHEN excluded.refresh='' "
                        "THEN tokens.refresh ELSE excluded.refresh END",
                        [f"x:{account_key}", token,
                         time.time() + max(60.0, float(ttl_s)), refresh])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass


def _cached_tokens() -> list[str]:
    if CTX is None:
        return []
    try:
        with closing(sqlite3.connect(CTX.data_path(STATE_DB),
                                     timeout=15)) as con, con:
            rows = con.execute("SELECT token, refresh FROM tokens"
                               ).fetchall()
            return [str(v) for r in rows or [] for v in r if v]
    except Exception:  # noqa: BLE001
        return []


def _refresh_token(account: dict, refresh_token: str) -> dict:
    """POST /2/oauth2/token grant_type=refresh_token (Authorization Code
    with PKCE; confidential clients use Basic auth, public clients put
    client_id in the body). Returns {ok, error?, access_token?,
    refresh_token?, expires_in?, expires_at?} — never raises. X rotates
    the refresh token on every refresh."""
    if not refresh_token:
        return {"ok": False, "error": ("BAD_CONFIG: account "
                f"'{account['key']}' has no refresh_token — authorize the "
                "account once with the Authorization Code + PKCE flow and "
                "paste both tokens into x_accounts_json (see the README)")}
    if not account["client_id"]:
        return {"ok": False, "error": ("BAD_CONFIG: account "
                f"'{account['key']}' has no client_id — the token refresh "
                "needs the app's OAuth 2.0 Client ID")}
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if account["client_secret"]:
        basic = base64.b64encode(f"{account['client_id']}:"
                                 f"{account['client_secret']}".encode())
        headers["Authorization"] = "Basic " + basic.decode()
    else:
        form["client_id"] = account["client_id"]
    resp = _http("POST", f"https://{API_HOST}/2/oauth2/token",
                 headers=headers, body=urllib.parse.urlencode(form))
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
    new_refresh = str((data or {}).get("refresh_token") or "").strip()
    expires_in = int((data or {}).get("expires_in") or ACCESS_TOKEN_TTL_S)
    _store_cached_token(account["key"], token, new_refresh,
                        max(60, expires_in - TOKEN_MARGIN_S))
    _journal("token_refreshed", account=account["key"],
             ttl_hours=round(expires_in / 3600, 1))
    return {"ok": True, "access_token": token, "refresh_token": new_refresh,
            "expires_in": expires_in,
            "expires_at": _iso_z(time.time() + expires_in)}


def _effective_token(account: dict) -> str:
    """The freshest access token: fs-jail cache -> secret. A cache token
    inside the refresh margin triggers an automatic refresh first."""
    cached, _ = _cached_token(account["key"])
    if cached:
        return cached
    if account.get("refresh_token") or _cached_refresh(account["key"]):
        refreshed = _refresh_token(account, _cached_refresh(account["key"])
                                   or account["refresh_token"])
        if refreshed.get("ok"):
            return str(refreshed["access_token"])
        # fall through to the static token — the API call will report the
        # real error and the one-retry ladder gets another chance
        CTX.log("warn", f"auto refresh failed for '{account['key']}': "
                        f"{_scrub(refreshed.get('error', ''))}")
    return account["access_token"]


# ---------------------------------------------------------------- journal
def _append_jsonl(path: str, obj: dict, cap: int) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(obj, ensure_ascii=False)[:cap] + "\n")


def _journal(note: str, **fields) -> None:
    if CTX is None:
        return
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "note": note}
    line.update(fields)
    try:
        _append_jsonl(CTX.data_path(EVENTS_JOURNAL), line, JOURNAL_LINE_CAP)
    except Exception:  # noqa: BLE001 — the journal is best-effort
        pass


def _audit(event: str, **fields) -> None:
    """One JSONL line in audit.jsonl for every state-changing op."""
    if CTX is None:
        return
    record = {"ts": _iso_z(time.time()), "plugin": "x-connector",
              "stamp": AUDIT_STAMP, "event": event}
    record.update(fields)
    try:
        _append_jsonl(CTX.data_path(AUDIT_FILE), record, AUDIT_LINE_CAP)
    except Exception:  # noqa: BLE001 — audit degrades to the event bell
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
    """api.x.com / api.twitter.com / upload.twitter.com through ctx.http
    — fixed hosts, no surprises."""

    kind = "api"

    def api_call(self, method: str, path: str, *, host: str = API_HOST,
                 query=None, json_body=None) -> dict:
        url = f"https://{host}/{str(path).lstrip('/')}"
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
    """api.x.com THROUGH the account's Dolphin profile proxy and CDP page
    jobs over x.com/twitter.com — the loopback bridge sidecar does the
    proxied call, the binary media chunks and the browser work. No proxy
    data is stored here: the bridge resolves it from the Anty profile at
    call time."""

    kind = "dolphin"

    def __init__(self, account: dict):
        self.account = account

    def _bridge_post(self, endpoint: str, payload: dict) -> dict:
        headers = {"Content-Type": "application/json"}
        token = _secret("x_bridge_token")
        if token:
            headers["X-Bridge-Token"] = token
        return _http("POST", f"{_bridge_url()}{endpoint}", headers=headers,
                     body=json.dumps(payload, ensure_ascii=False))

    def _bridge_error(self, resp: dict, data: dict, what: str) -> dict:
        if int(resp.get("status") or 0) == 401 or \
                data.get("code") == "BRIDGE_AUTH":
            return {"ok": False,
                    "error": f"DOLPHIN_UNAVAILABLE: bridge rejected the "
                             f"X-Bridge-Token (set the same token in the "
                             f"x_bridge_token secret and TARELGO_BRIDGE_TOKEN)"}
        return {"ok": False, "error": what}

    def api_call(self, method: str, path: str, *, host: str = API_HOST,
                 query=None, json_body=None) -> dict:
        resp = self._bridge_post("/api", {
            "method": method.upper(), "host": host,
            "path": str(path).lstrip("/"), "query": query or {},
            "json_body": json_body, "access_token": _current_token(),
            "profile_id": self.account.get("profile_id")})
        if resp.get("error") and not resp.get("status"):
            return {"ok": False, "status": 0, "data": None, "text": "",
                    "rate_headers": {},
                    "error": ("DOLPHIN_UNAVAILABLE: the X bridge sidecar "
                              f"is not reachable at {_bridge_url()} — "
                              "start it on the Dolphin Anty host: python "
                              "bridge/main.py serve --host 127.0.0.1 "
                              "--port 8084 (see the plugin README)")}
        try:
            data = json.loads(resp.get("text") or "{}")
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return {"ok": False, "status": 0, "data": None, "text": "",
                    "rate_headers": {},
                    "error": "bridge answer was not a JSON object"}
        if int(resp.get("status") or 0) == 401 or \
                data.get("code") == "BRIDGE_AUTH":
            return self._bridge_error(resp, data, "")
        return {"ok": bool(resp.get("ok")),
                "status": int(resp.get("status") or 0), "data": data,
                "text": str(data.get("text") or ""), "error": "",
                "rate_headers": data.get("rate_limit") or {}}

    def page_job(self, op: str, url: str, js: str = "",
                 timeout_s: int = 30) -> dict:
        """One CDP page job over the account's running Dolphin profile."""
        resp = self._bridge_post("/page", {
            "op": op, "url": url, "js": js, "timeout_s": timeout_s,
            "profile_id": self.account.get("profile_id")})
        if resp.get("error") and not resp.get("status"):
            return {"ok": False, "error": "DOLPHIN_UNAVAILABLE: the X "
                    f"bridge sidecar is not reachable at {_bridge_url()}"}
        try:
            data = json.loads(resp.get("text") or "{}")
        except ValueError:
            data = {}
        if not isinstance(data, dict) or not data.get("ok"):
            if isinstance(data, dict):
                return self._bridge_error(resp, data,
                                          _scrub(str(data.get("error")
                                                     or "page job failed")))
            return {"ok": False, "error": "bridge answer was not a JSON "
                                          "object"}
        return {"ok": True, "result": data.get("result") or {}}


def _current_token() -> str:
    return globals().get("_ACTIVE_TOKEN", "")


def _connect(params: dict) -> tuple[dict, object, str]:
    """connect(): validate config, apply the api-mode pool rule, select
    the transport by the account's connection_mode. Returns
    (account, transport, error)."""
    err, pool = _accounts()
    if err:
        return {}, None, err
    account, err = _pick_account(params, pool)
    if err:
        return {}, None, err
    if account["connection_mode"] not in ("api", "dolphin"):
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' has "
                          "connection_mode='"
                          f"{account['connection_mode'][:20]}' — valid "
                          "modes are api (or direct) and dolphin")
    state = _direct_limit_state(pool)
    if account["connection_mode"] == "api":
        if state["over_limit"] and state["policy"] == "refuse":
            _journal("api_mode_refused", account=account["key"],
                     count=state["count"], limit=state["limit"])
            _emit("custom.x.refused",
                  {"code": "DIRECT_MODE_LIMIT", "account": account["key"]})
            return {}, None, (f"DIRECT_MODE_LIMIT: {state['count']} "
                              "accounts run in api mode "
                              f"(limit {state['limit']}) — mass work "
                              "without browser isolation gets accounts "
                              "flagged; switch the pool to "
                              "connection_mode=dolphin (Dolphin Anty "
                              "profiles) or raise x_direct_accounts_limit "
                              "deliberately")
        if not account["access_token"] and \
                not _cached_token(account["key"])[0]:
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has "
                              "no access_token — run the Authorization "
                              "Code + PKCE flow once (access_token + "
                              "refresh_token, see the README)")
        if state["over_limit"]:
            CTX.log("warn", f"api-mode over limit ({state['count']}/"
                            f"{state['limit']}) on account "
                            f"'{account['key']}' — policy=warn, proceeding")
        globals()["_ACTIVE_TOKEN"] = _effective_token(account)
        return account, DirectTransport(), ""
    # dolphin mode
    if not account["profile_id"]:
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' is in "
                          "dolphin mode but has no profile_id — set the "
                          "Dolphin Anty profile id (see the "
                          "dolphin-connector plugin, "
                          "dolphin_ensure_account_profile with "
                          "namespace=x)")
    globals()["_ACTIVE_TOKEN"] = _effective_token(account)
    return account, DolphinTransport(account), ""


def _disconnect() -> None:
    """disconnect(): HTTP is stateless — just drop the cached token."""
    globals()["_ACTIVE_TOKEN"] = ""


# ------------------------------------------------------- local rate guards
def _sql(query: str, args: list, fetch: bool = False):
    """One SQLite statement against the fs-jail state db (WAL)."""
    with closing(sqlite3.connect(CTX.data_path(STATE_DB),
                                 timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS budgets("
                    " key TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                    " PRIMARY KEY(key, bucket))")
        con.execute("CREATE TABLE IF NOT EXISTS posts("
                    " key TEXT, ts REAL, PRIMARY KEY(key, ts))")
        con.execute("CREATE TABLE IF NOT EXISTS kv("
                    " key TEXT PRIMARY KEY, val TEXT)")
        if fetch:
            return con.execute(query, args).fetchone()
        con.execute(query, args)


def _interaction_ok(account_key: str, cap: int) -> bool:
    """15-minute bucket budget for reads and social interactions."""
    if CTX is None:
        return True
    bucket = str(int(time.time() // INTERACTION_PERIOD_S))
    row = _sql("SELECT count FROM budgets WHERE key=? AND bucket=?",
               [f"act:{account_key}", bucket], fetch=True)
    if int(row[0] or 0) >= cap:
        return False
    _sql("INSERT INTO budgets(key, bucket, count) VALUES(?,?,1) "
         "ON CONFLICT(key, bucket) DO UPDATE SET count=count+1",
         [f"act:{account_key}", bucket])
    return True


def _posts_count(account_key: str, since: float) -> int:
    row = _sql("SELECT count(*) FROM posts WHERE key=? AND ts>=?",
               [account_key, since], fetch=True)
    return int(row[0] or 0)


def _record_post(account_key: str) -> None:
    try:
        _sql("INSERT OR REPLACE INTO posts(key, ts) VALUES(?,?)",
             [account_key, time.time()])
    except Exception:  # noqa: BLE001 — the budget is a guard, not the path
        pass


def _budget_precheck(op: str, account: dict) -> str:
    """Refusal message BEFORE the platform call, '' when the budget is
    fine. A refused write never consumes the budget guess twice — posts
    are recorded on the ACTUAL accepted response only."""
    key = account["key"]
    if op in POST_OPS:
        cap24 = _int_cfg("x_post_per_24h", 50, 1, 100000)
        if _posts_count(key, time.time() - 86400) >= cap24:
            return (f"RATE_BUDGET_EXCEEDED: posts for account '{key}' hit "
                    f"the local cap of {cap24} per rolling 24 h "
                    "(x_post_per_24h) — set it to YOUR tier's number from "
                    "the developer portal")
        month_start = datetime.date.today().replace(day=1)
        capm = _int_cfg("x_monthly_posts", 450, 1, 1000000)
        if _posts_count(key, time.mktime(month_start.timetuple())) >= capm:
            return (f"RATE_BUDGET_EXCEEDED: posts for account '{key}' hit "
                    f"the local cap of {capm} per calendar month "
                    "(x_monthly_posts) — set it to YOUR tier's number "
                    "from the developer portal")
    if op in INTERACTION_OPS:
        capr = _int_cfg("x_read_per_15m", 60, 1, 100000)
        if not _interaction_ok(key, capr):
            return (f"RATE_BUDGET_EXCEEDED: api calls for account '{key}' "
                    f"hit the local cap of {capr} per 15 minutes "
                    "(x_read_per_15m, reads and social interactions) — "
                    "set it to YOUR tier's numbers from the developer "
                    "portal")
    return ""


# ------------------------------------------------- api call + backoff ladder
def _parse_api(resp: dict) -> dict:
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "text": str(resp.get("text") or ""), "error": "",
           "code": "", "rate_limited": False, "token_invalid": False,
           "scope_missing": False,
           "rate_headers": resp.get("headers") or resp.get("rate_headers")
           or {}}
    if resp.get("error") and not out["status"]:
        out["error"] = _scrub(resp["error"])
        return out
    if out["text"]:
        try:
            out["data"] = json.loads(out["text"])
        except ValueError:
            out["data"] = None
    data = out["data"] if isinstance(out["data"], dict) else {}
    detail, api_code = "", ""
    if isinstance(data.get("errors"), list) and data["errors"]:
        detail = str(data["errors"][0].get("message") or "")
        api_code = str(data["errors"][0].get("code") or "")
    detail = detail or str(data.get("detail") or "")
    out["code"] = api_code
    if out["ok"]:
        return out
    hdrs = [f"{k}={out['rate_headers'][k]}" for k in RATE_HEADER_KEYS
            if str(out["rate_headers"].get(k) or "").strip()]
    hdr_line = "; ".join(hdrs)
    if out["status"] == 429:
        out["rate_limited"] = True
        out["error"] = _scrub("X rate limit hit (HTTP 429"
                              + (f", {hdr_line}" if hdr_line else
                                 ", rate-limit headers not exposed by the "
                                 "transport") + f"): "
                              f"{detail or out['text'][:120]}")
    elif out["status"] == 401:
        out["token_invalid"] = True
        out["error"] = _scrub(f"X rejected the access token (HTTP 401): "
                              f"{detail or out['text'][:160]}")
    elif out["status"] == 403:
        blob = f"{data.get('title') or ''} {data.get('type') or ''} " \
               f"{detail}".lower()
        if "scope" in blob or "permission" in blob or \
                "not allowed" in blob or "client-not-enrolled" in blob:
            out["scope_missing"] = True
            out["error"] = _scrub(f"X refused the call (HTTP 403): "
                                  f"{detail or out['text'][:200]}")
        else:
            out["error"] = _scrub(f"X refused the call (HTTP 403, code "
                                  f"{api_code or '?'}): "
                                  f"{detail or out['text'][:200]}")
    else:
        out["error"] = _scrub(f"X API error (HTTP {out['status']}, code "
                              f"{api_code or '?'}): "
                              f"{detail or out['text'][:200]}")
    return out


def _api(transport, account: dict, method: str, path: str, *,
         host: str = API_HOST, query=None, json_body=None,
         allow_refresh_retry: bool = True) -> dict:
    """execute(): one API call with the automatic token-refresh ladder —
    an invalid/expired access token triggers ONE refresh + retry. READS
    back off exponentially on rate limits; WRITES never auto-retry
    (a blind publish retry would double-post)."""
    method = method.upper()
    attempt = 0
    refreshed = False
    while True:
        parsed = _parse_api(transport.api_call(method, path, host=host,
                                               query=query,
                                               json_body=json_body))
        if parsed["token_invalid"] and allow_refresh_retry and not refreshed:
            refreshed = True
            res = _refresh_token(account, _cached_refresh(account["key"])
                                 or account["refresh_token"])
            if res.get("ok"):
                globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
                continue
            parsed["error"] = (f"TOKEN_REFRESH_FAILED: "
                               f"{_scrub(res.get('error', ''))} — the "
                               "access token is expired and the refresh "
                               "token refused to mint a new one; "
                               "re-authorize the account (PKCE flow, see "
                               "the README)")
            return parsed
        if parsed["rate_limited"] and method != "GET":
            # a WRITE is never retried — surface everything structured
            parsed["error"] = ("RATE_LIMITED_WRITE: X refused the write "
                               "with HTTP 429 and the connector NEVER "
                               "auto-retries a publish (a blind retry "
                               "would double-post). " + parsed["error"])
            return parsed
        if not parsed["rate_limited"]:
            return parsed
        attempt += 1
        if method != "GET" or attempt > len(BACKOFF_S):
            return parsed
        delay = BACKOFF_S[attempt - 1]
        CTX.log("warn", f"X rate limit — GET {str(path)[:50]} retry "
                        f"{attempt}/{len(BACKOFF_S)} in {delay:.0f}s")
        time.sleep(delay)


def _scope_refusal(op: str, account: dict) -> str:
    """Pre-flight scope check against the account's DECLARED scopes.
    The runtime 403 case is handled in _parse_api."""
    declared = str(account.get("scopes") or "").split()
    if not declared:
        return ""
    missing = [s for s in SCOPE_REQUIRED.get(op, ()) if s not in declared]
    if not missing:
        return ""
    return (f"ACTION_SCOPE_MISSING: account '{account['key']}' declares "
            f"scopes '{' '.join(declared)}' but '{op}' needs "
            f"'{' '.join(missing)}' — re-authorize the account with the "
            "wider scope set (Authorization Code + PKCE)")


def _runtime_scope(parsed: dict, op: str) -> str:
    if not parsed.get("scope_missing"):
        return ""
    return (f"ACTION_SCOPE_MISSING: X refused '{op}' — the account's OAuth "
            "2.0 scopes/tier do not cover it (the API's own words: "
            + parsed["error"].split(": ", 1)[-1][:200] + " — re-authorize "
            "with the wider scope or upgrade the app's tier)")


def _precheck(op: str, account: dict) -> str:
    """One-shot pre-flight: declared-scope check + local budget guard.
    '' when the call may proceed. Never consumes a budget on refusal:
    the post counters only advance on the ACTUAL accepted response."""
    return _scope_refusal(op, account) or _budget_precheck(op, account)


# ------------------------------------------------------------- text limits
def _weighted_len(text: str) -> int:
    """X weights most CJK/emoji code points as 2 and URLs as 23 (t.co)
    — honest approximation; the API's own refusal stays final."""
    total, pos = 0, 0
    for m in _URL_RE.finditer(text):
        total += sum(2 if ord(c) >= 0x1100 else 1
                     for c in text[pos:m.start()]) + 23
        pos = m.end()
    return total + sum(2 if ord(c) >= 0x1100 else 1 for c in text[pos:])


def _text_limit_check(text: str) -> str:
    weight = _weighted_len(text)
    if weight > TEXT_LIMIT:
        return (f"TEXT_TOO_LONG: the tweet weighs {weight} weighted "
                f"characters (limit {TEXT_LIMIT}) — X counts URLs as 23 "
                "and most emoji/CJK as 2; shorten the text and retry")
    return ""


# ------------------------------------------------------- user id resolution
def _resolve_user_id(account: dict, transport) -> tuple[str, str]:
    """(user_id, error) — account field first, then GET /2/users/me with
    a cache in the fs jail so a patrol trail does not re-lookup."""
    if account.get("user_id"):
        return account["user_id"], ""
    try:
        row = _sql("SELECT val FROM kv WHERE key=?",
                   [f"uid:{account['key']}"], fetch=True)
        if row and row[0]:
            return str(row[0]), ""
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass
    parsed = _api(transport, account, "GET", "/2/users/me",
                  query={"user.fields": "id,username"})
    if not parsed["ok"]:
        return "", parsed["error"]
    uid = str(((parsed.get("data") or {}).get("data") or {}).get("id") or "")
    if not uid:
        return "", _scrub("users/me answered without an id: "
                          f"{parsed['text'][:120]}")
    try:
        _sql("INSERT OR REPLACE INTO kv(key, val) VALUES(?,?)",
             [f"uid:{account['key']}", uid])
    except Exception:  # noqa: BLE001
        pass
    return uid, ""


def _resolve_target_user(account: dict, transport, params: dict) \
        -> tuple[str, str]:
    """(target_user_id, error) from target_user_id or target_username."""
    uid = str(params.get("target_user_id") or "").strip()
    if uid:
        return uid, ""
    handle = str(params.get("target_username") or "").strip().lstrip("@")
    if not handle:
        return "", ("BAD_CONFIG: target_user_id or target_username is "
                    "required")
    parsed = _api(transport, account, "GET",
                  "/2/users/by/username/" + urllib.parse.quote(handle),
                  query={"user.fields": "id,username"})
    if not parsed["ok"]:
        return "", parsed["error"]
    tid = str(((parsed.get("data") or {}).get("data") or {}).get("id") or "")
    if not tid:
        return "", _scrub(f"username lookup for @{handle[:40]} answered "
                          f"without an id: {parsed['text'][:120]}")
    return tid, ""


# ------------------------------------------------------------ publish ops
def _op_publish(params: dict, run_ctx: dict, account: dict, transport,
                reply_to: str = "") -> tuple[bool, str]:
    """Low-level API publish (x_reply sets reply_to). Scope and budget
    pre-checks happen ONCE in _op_social before the engine dispatch."""
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not text:
        return False, ("BAD_CONFIG: text is required ({text} carries the "
                       "run draft)")
    limit_err = _text_limit_check(text)
    if limit_err:
        return False, limit_err
    body: dict = {"text": text}
    media_ids = params.get("media_media_ids") or params.get("media_ids")
    if isinstance(media_ids, str):
        try:
            media_ids = json.loads(media_ids)
        except ValueError:
            return False, ("BAD_CONFIG: media_media_ids must be a JSON "
                           "list of ids from x_media_upload")
    if media_ids:
        ids = [str(m).strip() for m in (media_ids or []) if str(m).strip()]
        if not ids:
            return False, "BAD_CONFIG: media_media_ids is empty"
        body["media"] = {"media_ids": ids[:4]}
    if reply_to:
        body["reply"] = {"in_reply_to_tweet_id": str(reply_to)}
    op = "x_reply" if reply_to else "x_publish"
    parsed = _api(transport, account, "POST", "/2/tweets", json_body=body)
    if not parsed["ok"]:
        return False, _runtime_scope(parsed, op) or parsed["error"]
    data = (parsed.get("data") or {}).get("data") or {}
    tweet_id = str(data.get("id") or "")
    if not tweet_id:
        return False, _scrub("publish answered without a tweet id: "
                             f"{parsed['text'][:160]}")
    _record_post(account["key"])
    try:
        run_ctx.setdefault("vars", {})["x"] = {
            "post": {"tweet_id": tweet_id, "text": text[:280],
                     "reply_to": reply_to, "account": account["key"],
                     "url": f"https://x.com/i/web/status/{tweet_id}"}}
    except Exception:  # noqa: BLE001
        pass
    _audit("publish", account=account["key"], tweet_id=tweet_id,
           reply_to=reply_to, transport=transport.kind,
           media=len(body.get("media", {}).get("media_ids", [])))
    _journal("published", account=account["key"], tweet_id=tweet_id,
             reply_to=reply_to, engine=transport.kind)
    kind = "reply" if reply_to else "post"
    _emit("custom.x.post", {"account": account["key"], "kind": kind,
                            "tweet_id": tweet_id, "reply_to": reply_to})
    tail = f" -> {reply_to}" if reply_to else ""
    return True, (f"{kind} posted: {tweet_id}{tail} "
                  f"(https://x.com/i/web/status/{tweet_id})")


def _op_delete_post(params: dict, run_ctx: dict, account: dict,
                    transport) -> tuple[bool, str]:
    tweet_id = str(params.get("tweet_id") or
                   params.get("post_id") or "").strip()
    if not tweet_id:
        return False, "BAD_CONFIG: tweet_id is required"
    parsed = _api(transport, account, "DELETE",
                  f"/2/tweets/{urllib.parse.quote(tweet_id)}")
    if not parsed["ok"]:
        return False, _runtime_scope(parsed, "x_delete_post") \
            or parsed["error"]
    deleted = bool(((parsed.get("data") or {}).get("data") or {})
                   .get("deleted"))
    _audit("delete_post", account=account["key"], tweet_id=tweet_id,
           deleted=deleted, transport=transport.kind)
    _journal("deleted", account=account["key"], tweet_id=tweet_id)
    return True, (f"tweet {tweet_id} deleted" if deleted else
                  f"delete for {tweet_id} accepted by the API "
                  f"(deleted flag: {deleted})")


# ------------------------------------------------------- social op recipes
def _click_js(state: str, confirm_selector: str = "") -> str:
    """One CDP recipe: click the data-testid anchor, then an optional
    confirmation-sheet selector (retweet/unfollow dialogs)."""
    confirm = ""
    if confirm_selector:
        confirm = ("var confirm=document.querySelector("
                   f"'{confirm_selector}');"
                   "if(confirm){confirm.click();"
                   f"return 'clicked:{state}+confirm'}}")
    return (f"(function(){{var el=document.querySelector("
            f"'[data-testid=\"{state}\"]');"
            f"if(!el)return 'DOM_NOT_FOUND';"
            f"el.click();{confirm}"
            f"return 'clicked:{state}'}})()")


def _compose_js(safe: str) -> str:
    """The x.com compose-box recipe (dolphin engine): fill the tweet
    textbox, then click the compose button. Assembled by concatenation —
    the JS braces make str.format unusable on this template."""
    return ("(function(){var box=document.querySelector("
            "'[data-testid=\"tweetTextarea_0\"]')"
            "||document.querySelector('div[role=\"textbox\"]'"
            "[contenteditable=\"true\"]');"
            "if(!box)return 'DOM_NOT_FOUND';"
            "box.focus();document.execCommand('insertText',false,"
            f"'{safe}');"
            "var btn=document.querySelector("
            "'[data-testid=\"tweetButton\"]')"
            "||document.querySelector("
            "'[data-testid=\"tweetButtonInline\"]');"
            "if(!btn)return 'TEXT_ENTERED_NO_BUTTON';"
            "btn.click();return 'clicked:compose-button'})()")

_DELETE_JS = ("(function(){var caret=document.querySelector("
              "'[data-testid=\"caret\"]');"
              "if(!caret)return 'DOM_NOT_FOUND';"
              "caret.click();"
              "var item=document.querySelector("
              "'[role=\"menuitem\"][data-testid=\"delete\"]');"
              "if(!item)return 'DOM_NOT_FOUND';"
              "item.click();"
              "var confirm=document.querySelector("
              "'[data-testid=\"confirmationSheetConfirm\"]');"
              "if(!confirm)return 'DOM_NOT_FOUND';"
              "confirm.click();return 'clicked:delete+confirm'})()")


def _social_js(op: str, params: dict, run_ctx: dict) -> tuple[str, str]:
    """(url, js) for one CDP data-testid recipe. 'DOM_NOT_FOUND' inside
    the JS result is reported honestly as SELECTOR_NOT_FOUND."""
    tweet_id = str(params.get("tweet_id") or params.get("post_id")
                   or "").strip()
    handle = str(params.get("author_username") or "").strip().lstrip("@")
    status_url = (f"https://x.com/{handle}/status/{tweet_id}" if handle
                  else f"https://x.com/i/web/status/{tweet_id}")
    if op in ("x_like", "x_unlike", "x_retweet", "x_unretweet"):
        if not tweet_id:
            return "", "BAD_CONFIG: tweet_id is required"
        if op == "x_like":
            return status_url, _click_js("like")
        if op == "x_unlike":
            return status_url, _click_js("unlike")
        if op == "x_retweet":
            return status_url, _click_js("retweet",
                                         '[data-testid="retweetConfirm"]')
        return status_url, _click_js("unretweet",
                                     '[data-testid="unretweetConfirm"]')
    if op in ("x_follow", "x_unfollow"):
        target = str(params.get("target_username") or "").strip().lstrip("@")
        if not target:
            return "", ("BAD_CONFIG: target_username is required for the "
                        "dolphin engine (target_user_id has no web page)")
        if op == "x_follow":
            return f"https://x.com/{target}", _click_js("follow")
        return (f"https://x.com/{target}",
                _click_js("unfollow",
                          '[data-testid="confirmationSheetConfirm"]'))
    if op in ("x_publish", "x_reply"):
        text = str(params.get("text") or "").replace(
            "{text}", str(run_ctx.get("llm_output") or "")).strip()
        if not text:
            return "", ("BAD_CONFIG: text is required ({text} carries the "
                        "draft)")
        limit_err = _text_limit_check(text)
        if limit_err:
            return "", limit_err
        if op == "x_reply":
            if not tweet_id:
                return "", "BAD_CONFIG: in_reply_to_tweet_id is required"
            url = status_url
        else:
            url = "https://x.com/compose/post"
        safe = text[:280].replace("\\", "\\\\").replace("'", "\\'")
        return url, _compose_js(safe)
    if op == "x_delete_post":
        if not tweet_id:
            return "", "BAD_CONFIG: tweet_id is required"
        return status_url, _DELETE_JS
    return "", "BAD_CONFIG: unknown social op"


def _op_social(op: str, params: dict, run_ctx: dict, account: dict,
               transport) -> tuple[bool, str]:
    """The TWO engines. api: the official OAuth 2.0 endpoint (scope
    pre-check + runtime 403 -> ACTION_SCOPE_MISSING). dolphin: a CDP page
    job over the account's Dolphin profile with data-testid anchors — a
    changed web UI is reported honestly as SELECTOR_NOT_FOUND, never
    faked as success. Budget and scope pre-checks run exactly once here,
    before the engine dispatch."""
    if transport.kind not in ("api", "dolphin"):
        _emit("custom.x.refused",
              {"code": "ACTION_REQUIRES_DOLPHIN", "op": op,
               "account": account["key"]})
        return False, (f"ACTION_REQUIRES_DOLPHIN: account "
                       f"'{account['key']}' has no valid engine — "
                       "connection_mode must be api (or direct) or dolphin")
    if op in SCOPE_REQUIRED and transport.kind == "api":
        refused = _scope_refusal(op, account)
        if refused:
            _emit("custom.x.refused",
                  {"code": "ACTION_SCOPE_MISSING", "op": op,
                   "account": account["key"]})
            return False, refused
    budget = _budget_precheck(op, account)
    if budget:
        return False, budget
    if transport.kind == "dolphin":
        if op == "x_reply":
            params = dict(params)
            params["tweet_id"] = str(params.get("in_reply_to_tweet_id")
                                     or params.get("tweet_id") or "")
        url, js = _social_js(op, params, run_ctx)
        if not url:
            return False, js  # carries the BAD_CONFIG message
        result = transport.page_job("eval", url, js, timeout_s=45)
        if not result.get("ok"):
            return False, result.get("error", "page job failed")
        value = str((result.get("result") or {}).get("value") or "")
        if "DOM_NOT_FOUND" in value:
            return False, ("SELECTOR_NOT_FOUND: X's web UI no longer "
                           "matches the known data-testid anchors for "
                           f"'{op}' — the connector refuses to fake "
                           "success; verify the page manually (a bridge "
                           "screenshot job) or update the recipe")
        if "TEXT_ENTERED_NO_BUTTON" in value:
            return False, ("SELECTOR_NOT_FOUND: the compose-button anchor "
                           "is gone — the draft was typed into the box but "
                           "NOT posted, and the connector refuses to fake "
                           "success; verify the page manually (a bridge "
                           "screenshot job) or update the recipe")
        if op in POST_OPS:
            _record_post(account["key"])
        _journal("social_done", account=account["key"], op=op,
                 result=value[:80], url=url[:120])
        _audit("social", account=account["key"], op=op, engine="dolphin",
               url=url[:120])
        caveat = (" — verify the result in the web UI; CDP clicks cannot "
                  "be confirmed server-side"
                  if op in ("x_publish", "x_reply", "x_delete_post")
                  else "")
        return True, f"{op} done on {url[:80]} ({value[:60]}){caveat}"
    # api engine (budget and scope already checked above)
    if op in ("x_publish", "x_reply"):
        reply_to = str(params.get("in_reply_to_tweet_id") or "").strip() \
            if op == "x_reply" else ""
        return _op_publish(params, run_ctx, account, transport,
                           reply_to=reply_to)
    if op == "x_delete_post":
        return _op_delete_post(params, run_ctx, account, transport)
    tweet_id = str(params.get("tweet_id") or params.get("post_id")
                   or "").strip()
    if op in ("x_like", "x_unlike", "x_retweet", "x_unretweet"):
        if not tweet_id:
            return False, "BAD_CONFIG: tweet_id is required"
        uid, err = _resolve_user_id(account, transport)
        if err:
            return False, err
        qid = urllib.parse.quote(tweet_id)
        verb = "likes" if op in ("x_like", "x_unlike") else "retweets"
        if op in ("x_like", "x_retweet"):
            parsed = _api(transport, account, "POST",
                          f"/2/users/{uid}/{verb}",
                          json_body={"tweet_id": tweet_id})
        else:
            parsed = _api(transport, account, "DELETE",
                          f"/2/users/{uid}/{verb}/{qid}")
        if not parsed["ok"]:
            return False, _runtime_scope(parsed, op) or parsed["error"]
        applied = bool(((parsed.get("data") or {}).get("data") or {})
                       .get("liked"))
        _audit("social", account=account["key"], op=op, engine="api",
               tweet_id=tweet_id, applied=applied)
        extra = "" if applied else " (API reports no change)"
        return True, f"{op} applied to {tweet_id}{extra}"
    if op in ("x_follow", "x_unfollow"):
        tid, err = _resolve_target_user(account, transport, params)
        if err:
            return False, err
        uid, err = _resolve_user_id(account, transport)
        if err:
            return False, err
        if op == "x_follow":
            parsed = _api(transport, account, "POST",
                          f"/2/users/{uid}/following",
                          json_body={"target_user_id": tid})
        else:
            parsed = _api(transport, account, "DELETE",
                          f"/2/users/{uid}/following/"
                          f"{urllib.parse.quote(tid)}")
        if not parsed["ok"]:
            return False, _runtime_scope(parsed, op) or parsed["error"]
        _audit("social", account=account["key"], op=op, engine="api",
               target_user_id=tid)
        return True, f"{op} applied to user {tid}"
    return False, "BAD_CONFIG: unknown social op"


# ---------------------------------------------------------------- read ops
def _op_read_user(params: dict, run_ctx: dict, account: dict,
                  transport) -> tuple[bool, str]:
    refused = _precheck("x_read_user", account)
    if refused:
        return False, refused
    fields = str(params.get("fields") or
                 "id,name,username,description,public_metrics,verified," +
                 "created_at").strip()
    parsed = _api(transport, account, "GET", "/2/users/me",
                  query={"user.fields": fields})
    if not parsed["ok"]:
        return False, _runtime_scope(parsed, "x_read_user") \
            or parsed["error"]
    user = (parsed.get("data") or {}).get("data") or {}
    try:
        run_ctx.setdefault("vars", {})["x"] = {"user": user}
    except Exception:  # noqa: BLE001
        pass
    metrics = user.get("public_metrics") or {}
    return True, (f"@{user.get('username', '?')}: "
                  f"{metrics.get('followers_count', '?')} followers, "
                  f"{metrics.get('tweet_count', '?')} tweets")


def _op_read_mentions(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    refused = _precheck("x_read_mentions", account)
    if refused:
        return False, refused
    uid, err = _resolve_user_id(account, transport)
    if err:
        return False, err
    try:
        max_results = max(5, min(100, int(params.get("max_results") or 25)))
    except (TypeError, ValueError):
        max_results = 25
    fields = str(params.get("fields") or
                 "id,text,author_id,created_at,public_metrics," +
                 "in_reply_to_user_id,referenced_tweets").strip()
    parsed = _api(transport, account, "GET", f"/2/users/{uid}/mentions",
                  query={"max_results": max_results, "tweet.fields": fields})
    if not parsed["ok"]:
        return False, _runtime_scope(parsed, "x_read_mentions") \
            or parsed["error"]
    payload = parsed.get("data") or {}
    rows = payload.get("data") or []
    try:
        run_ctx.setdefault("vars", {})["x"] = {"mentions": rows,
                                               "meta": payload.get("meta")
                                               or {}}
    except Exception:  # noqa: BLE001
        pass
    return True, f"{len(rows)} mention(s) for user {uid}"


def _op_metrics(params: dict, run_ctx: dict, account: dict,
                transport) -> tuple[bool, str]:
    refused = _precheck("x_metrics", account)
    if refused:
        return False, refused
    tweet_id = str(params.get("tweet_id") or params.get("post_id")
                   or "").strip()
    if not tweet_id:
        return False, "BAD_CONFIG: tweet_id is required"
    fields = str(params.get("fields") or
                 "public_metrics,non_public_metrics,created_at").strip()
    parsed = _api(transport, account, "GET",
                  f"/2/tweets/{urllib.parse.quote(tweet_id)}",
                  query={"tweet.fields": fields})
    if not parsed["ok"]:
        return False, _runtime_scope(parsed, "x_metrics") or parsed["error"]
    data = (parsed.get("data") or {}).get("data") or {}
    metrics = data.get("public_metrics") or {}
    try:
        run_ctx.setdefault("vars", {})["x"] = {"metrics": data}
    except Exception:  # noqa: BLE001
        pass
    return True, (f"tweet {tweet_id}: likes "
                  f"{metrics.get('like_count', '?')}, retweets "
                  f"{metrics.get('retweet_count', '?')}, replies "
                  f"{metrics.get('reply_count', '?')}, quotes "
                  f"{metrics.get('quote_count', '?')}")


# ---------------------------------------------------------- media upload op
def _bridge_upload(payload: dict) -> dict:
    """One call to the bridge binary seam (POST /upload)."""
    headers = {"Content-Type": "application/json"}
    token = _secret("x_bridge_token")
    if token:
        headers["X-Bridge-Token"] = token
    resp = _http("POST", f"{_bridge_url()}/upload", headers=headers,
                 body=json.dumps(payload, ensure_ascii=False))
    if resp.get("error") and not resp.get("status"):
        return {"ok": False, "text": "", "data": {},
                "error": ("DOLPHIN_UNAVAILABLE: the X bridge sidecar is "
                          "not reachable at " + _bridge_url() + " — start "
                          "it on the Dolphin Anty host: cd "
                          "plugins/x-connector/bridge && pip install -r "
                          "requirements-bridge.txt && TARELGO_BRIDGE_TOKEN"
                          "=<shared> python main.py serve --host "
                          "127.0.0.1 --port 8084")}
    try:
        data = json.loads(resp.get("text") or "{}")
    except ValueError:
        data = {}
    if int(resp.get("status") or 0) == 401 or \
            data.get("code") == "BRIDGE_AUTH":
        return {"ok": False, "text": "", "data": {},
                "error": "DOLPHIN_UNAVAILABLE: bridge rejected the "
                         "X-Bridge-Token (set the same token in the "
                         "x_bridge_token secret and TARELGO_BRIDGE_TOKEN)"}
    return {"ok": bool(data.get("ok")), "text": str(resp.get("text") or ""),
            "data": data, "error": str(data.get("error") or "")}


def _media_command(transport, account: dict, command: str, media_id: str,
                   extra: dict | None = None, method: str = "POST") -> dict:
    """One v1.1 media command (INIT/APPEND/FINALIZE/STATUS) against
    upload.twitter.com."""
    query = {"command": command, "media_id": media_id}
    query.update(extra or {})
    return _api(transport, account, method, "/1.1/media/upload.json",
                host=UPLOAD_HOST, query=query)


def _op_media_upload(params: dict, run_ctx: dict, account: dict,
                     transport) -> tuple[bool, str]:
    """Chunked INIT/APPEND/FINALIZE via upload.twitter.com. INIT,
    FINALIZE and STATUS are JSON calls; the binary APPEND is multipart —
    it cannot ride the kernel transport, so the BRIDGE fetches/chunks/
    APPENDs the bytes. api (direct) mode refuses with
    MEDIA_UPLOAD_REQUIRES_BRIDGE + the exact bridge start command."""
    budget = _budget_precheck("x_media_upload", account)
    if budget:
        return False, budget
    if transport.kind != "dolphin":
        return False, (
            "MEDIA_UPLOAD_REQUIRES_BRIDGE: the binary APPEND chunk cannot "
            "ride the kernel transport — X's chunked media upload is "
            "fetched, chunked and APPENDed by the bridge sidecar. Start "
            "it: cd plugins/x-connector/bridge && pip install -r "
            "requirements-bridge.txt && TARELGO_BRIDGE_TOKEN=<shared> "
            "python main.py serve --host 127.0.0.1 --port 8084 — then "
            "switch this account to connection_mode=dolphin with a "
            f"profile_id (x_bridge_url points at {_bridge_url()})")
    media_url = str(params.get("media_url") or "").strip()
    content_b64 = str(params.get("content_base64") or "").strip()
    if not media_url and not content_b64:
        return False, ("BAD_CONFIG: media_url (public https URL) or "
                       "content_base64 (single chunk, max 5 MB) is "
                       "required")
    media_type = str(params.get("media_type") or "").strip().lower()
    if not media_type:
        guessed = {"jpg": "image/jpeg", "jpeg": "image/jpeg",
                   "png": "image/png", "gif": "image/gif",
                   "mp4": "video/mp4", "webp": "image/webp"}
        ext = media_url.rsplit(".", 1)[-1].lower()[:5] if media_url else ""
        media_type = guessed.get(ext, "image/jpeg")
    if not media_type.startswith(("image/", "video/")):
        return False, (f"BAD_CONFIG: media_type '{media_type[:40]}' is not "
                       "an image/* or video/* media type")
    category = str(params.get("category") or "").strip().lower()
    if not category:
        category = ("tweet_video" if media_type.startswith("video/")
                    else "tweet_gif" if media_type == "image/gif"
                    else "tweet_image")
    if content_b64:
        try:
            total_bytes = len(base64.b64decode(content_b64))
        except Exception:  # noqa: BLE001
            return False, "BAD_CONFIG: content_base64 is not valid base64"
        if total_bytes > MEDIA_B64_CHUNK_BYTES:
            return False, (f"BAD_CONFIG: content_base64 decodes to "
                           f"{total_bytes} bytes — one APPEND chunk is "
                           f"max {MEDIA_B64_CHUNK_BYTES} bytes; use "
                           "media_url and let the bridge chunk it")
    else:
        probe = _bridge_upload({"op": "probe", "media_url": media_url,
                                "profile_id": account.get("profile_id")})
        if not probe.get("ok"):
            return False, probe.get("error") or \
                _scrub(probe.get("text", "")[:200])
        try:
            total_bytes = int((probe.get("data") or {}).get("size") or 0)
        except (TypeError, ValueError):
            total_bytes = 0
        if total_bytes <= 0:
            return False, _scrub("bridge probe could not size "
                                 f"{media_url[:100]} — the URL must be "
                                 "public and respond to a HEAD/GET")
    if total_bytes > MEDIA_MAX_BYTES:
        return False, (f"BAD_CONFIG: media is {total_bytes} bytes — the "
                       f"INIT ceiling is {MEDIA_MAX_BYTES}")
    init = _media_command(transport, account, "INIT", "",
                          {"media_type": media_type,
                           "total_bytes": total_bytes,
                           "media_category": category})
    if not init["ok"]:
        return False, init["error"]
    media_id = str(((init.get("data") or {}).get("media_id_string"))
                   or (init.get("data") or {}).get("media_id") or "")
    if not media_id:
        return False, _scrub("INIT answered without a media_id: "
                             f"{init['text'][:160]}")
    if content_b64:
        app = _bridge_upload({"op": "append_b64", "media_id": media_id,
                              "content_base64": content_b64,
                              "segment_index": 0,
                              "access_token": _current_token(),
                              "profile_id": account.get("profile_id")})
    else:
        app = _bridge_upload({"op": "append_url", "media_id": media_id,
                              "media_url": media_url,
                              "access_token": _current_token(),
                              "profile_id": account.get("profile_id")})
    if not app.get("ok"):
        return False, (app.get("error") or _scrub("APPEND failed: "
                       f"{app.get('text', '')[:160]}"))
    fin = _media_command(transport, account, "FINALIZE", media_id)
    if not fin["ok"]:
        return False, fin["error"]
    processing = ((fin.get("data") or {}).get("processing_info") or {})
    state = str(processing.get("state") or "")
    tries = 0
    while state == "pending" and tries < MEDIA_STATUS_TRIES:
        try:
            wait = min(10, max(1, int(processing.get("check_after_secs")
                                      or 3)))
        except (TypeError, ValueError):
            wait = 3
        time.sleep(wait)
        tries += 1
        st = _media_command(transport, account, "STATUS", media_id,
                            method="GET")
        if not st["ok"]:
            return False, st["error"]
        processing = ((st.get("data") or {}).get("processing_info") or {})
        state = str(processing.get("state") or "")
        if state == "failed":
            return False, _scrub("media processing FAILED on X's side: "
                                 f"{fin['text'][:160]}"
                                 f"{processing.get('error') or ''}")
    alt_text = str(params.get("alt_text") or "").strip()
    if alt_text and state != "pending":
        meta = _api(transport, account, "POST",
                    "/1.1/media/metadata/create.json",
                    host=LEGACY_API_HOST,
                    json_body={"media_id_string": media_id,
                               "alt_text": {"text": alt_text[:1000]}})
        if not meta["ok"]:
            CTX.log("warn", f"alt_text refused (non-fatal): "
                            f"{_scrub(meta['error'])}")
    _audit("media_upload", account=account["key"], media_id=media_id,
           category=category, bytes=total_bytes, engine=transport.kind,
           chunks_via="bridge")
    _journal("media_uploaded", account=account["key"], media_id=media_id,
             category=category, bytes=total_bytes)
    try:
        run_ctx.setdefault("vars", {})["x"] = {
            "media": {"media_id": media_id, "category": category,
                      "bytes": total_bytes, "account": account["key"]}}
    except Exception:  # noqa: BLE001
        pass
    pending = (" — X is still processing the video/gif; give it a few "
               "seconds before x_publish" if state == "pending" else "")
    return True, (f"media uploaded: {media_id} ({category}, "
                  f"{total_bytes} bytes) — attach it with x_publish "
                  f"media_media_ids=[\"{media_id}\"]{pending}")


# --------------------------------------------------- refresh/pool/tail ops
def _op_refresh_token(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    res = _refresh_token(account, _cached_refresh(account["key"])
                         or account["refresh_token"])
    if not res.get("ok"):
        return False, res.get("error", "refresh failed")
    globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
    if res.get("refresh_token"):
        account["refresh_token"] = str(res["refresh_token"])
    try:
        run_ctx.setdefault("vars", {})["x"] = {
            "token": {"account": account["key"],
                      "expires_at": str(res.get("expires_at") or "")}}
    except Exception:  # noqa: BLE001
        pass
    return True, (f"access token refreshed for account '{account['key']}' "
                  f"(expires_at={res.get('expires_at') or 'unknown'}, "
                  "~2 h token); cached in the fs jail — if X rotated the "
                  "refresh token, the NEW one is cached there too")


def _op_accounts(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Pool status — flags only, no secrets; embeds the token_expires_at
    marker connector-guard 1.1 parses."""
    err, pool = _accounts()
    if err:
        return False, err
    state = _direct_limit_state(pool)
    bridge_ok = None  # unknown until a dolphin account asks
    rows, expiries = [], []
    for acc in pool.values():
        expiry = _token_expiry_iso(acc["key"])
        if expiry:
            expiries.append(expiry)
        row = {"account": acc["key"], "mode": acc["connection_mode"],
               "client_id": acc["client_id"],
               "token": bool(acc["access_token"])
               or bool(_cached_token(acc["key"])[0]),
               "refresh": bool(acc["refresh_token"])
               or bool(_cached_refresh(acc["key"])),
               "user_id": acc["user_id"], "username": acc["username"],
               "app_secret": bool(acc["app_secret"]),
               "scopes": acc["scopes"], "profile_id": acc["profile_id"],
               "token_expires_at": expiry}
        if acc["connection_mode"] == "dolphin":
            if bridge_ok is None:
                probe = _http("GET", f"{_bridge_url()}/health")
                bridge_ok = bool(probe.get("ok")) or bool(probe.get("status"))
            row["bridge"] = "up" if bridge_ok else "DOWN"
        rows.append(row)
    try:
        run_ctx.setdefault("vars", {})["x"] = {
            "accounts": rows,
            "direct": {k: state[k] for k in
                       ("count", "limit", "policy", "over_limit")}}
    except Exception:  # noqa: BLE001
        pass
    soonest = min(expiries) if expiries else "unknown"
    summary = (f"{len(rows)} account(s); api {state['count']}/"
               f"{state['limit']} (policy {state['policy']}"
               + (", OVER LIMIT" if state["over_limit"] else "")
               + f"); token_expires_at={soonest}")
    lines = [f"- {r['account']}: mode={r['mode']}"
             + ("" if r["mode"] == "api" else
                f", profile={r['profile_id'] or 'MISSING'}"
                + (f", bridge={r.get('bridge')}" if "bridge" in r else ""))
             + f", token={'yes' if r['token'] else 'NO'}"
             + f", refresh={'yes' if r['refresh'] else 'NO'}"
             + f", user_id={r['user_id'] or '-'}"
             + (f", username=@{r['username']}" if r["username"]
                else ", username=-")
             + f", webhook_secret={'yes' if r['app_secret'] else 'no'}"
             + f", scopes={r['scopes'] or 'undeclared'}"
             + f", token_expires_at={r['token_expires_at'] or 'unknown'}"
             for r in rows]
    return True, summary + "\n" + "\n".join(lines)


def _op_events_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    try:
        n = max(1, min(100, int(params.get("n") or 10)))
    except (TypeError, ValueError):
        n = 10
    rows = []
    try:
        with open(CTX.data_path(EVENTS_JOURNAL), "r",
                  encoding="utf-8") as fh:
            for ln in fh:
                try:
                    rows.append(json.loads(ln))
                except ValueError:
                    continue
    except (FileNotFoundError, TypeError, AttributeError):
        rows = []
    rows = rows[-n:]
    try:
        run_ctx.setdefault("vars", {})["x"] = {"events": rows}
    except Exception:  # noqa: BLE001
        pass
    lines = [f"{r.get('ts')} [{r.get('note')}] {r.get('type', '')}"
             f" {str(r.get('text', ''))[:60]}" for r in rows]
    return True, "\n".join(lines) or "no x webhook events yet"


# ----------------------------------------------------------------- webhook
def _verify_webhook_sig(body: str, app_secret: str, sig_header: str) \
        -> tuple[bool, str]:
    """X-Twitter-Webhooks-Signature: base64(HMAC-SHA256(app_secret,
    raw_body)). Fail-closed on anything missing or mismatched."""
    header = (sig_header or "").strip()
    if not header or not app_secret:
        return False, "missing signature or app_secret"
    expected = base64.b64encode(
        hmac.new(app_secret.encode(), body.encode("utf-8"),
                 hashlib.sha256).digest()).decode()
    return hmac.compare_digest(header, expected), ""


def _agent_event(payload: dict, account_id: str) -> list[dict]:
    """Canonical AgentEvent list from one Account Activity payload.
    Unknown shapes become type 'unknown' — the parser NEVER raises."""
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    events = []

    def ev(raw_event: str) -> dict:
        return {"provider": "x", "account_id": account_id,
                "event": str(raw_event)[:60], "verb": "", "actor_id": "",
                "actor_name": "", "target_id": "", "text": "", "ts": now,
                "raw_excerpt": ""}

    def sub(obj, key):
        val = obj.get(key)
        return val if isinstance(val, dict) else {}

    for tweet in (payload.get("tweet_create_events") or []):
        if not isinstance(tweet, dict):
            continue
        user = sub(tweet, "user")
        item = ev("tweet_create")
        item.update({"actor_id": str(user.get("id_str") or "")[:64],
                     "actor_name": str(user.get("screen_name") or "")[:80],
                     "tweet_id": str(tweet.get("id_str") or "")[:64],
                     "text": str(tweet.get("text")
                                 or tweet.get("full_text") or "")[:500]})
        if tweet.get("in_reply_to_status_id_str"):
            item.update({"type": "reply.created", "verb": "reply",
                         "target_id":
                             str(tweet.get("in_reply_to_status_id_str"))})
        else:
            item.update({"type": "post.created", "verb": "post",
                         "target_id": item["tweet_id"]})
        events.append(item)
    for fav in (payload.get("favorite_events") or []):
        if not isinstance(fav, dict):
            continue
        item = ev("favorite")
        item.update({"type": "reaction.added", "verb": "like",
                     "actor_id": str(sub(fav, "user").get("id_str")
                                     or "")[:64],
                     "actor_name": str(sub(fav, "user").get("screen_name")
                                       or "")[:80],
                     "target_id": str(sub(fav, "favorited_status")
                                      .get("id_str") or "")[:64]})
        events.append(item)
    for follow in (payload.get("follow_events") or []):
        if not isinstance(follow, dict):
            continue
        item = ev("follow")
        item.update({"type": "follow.created", "verb": "follow",
                     "actor_id": str(sub(follow, "source").get("id_str")
                                     or "")[:64],
                     "actor_name":
                         str(sub(follow, "source").get("screen_name")
                             or "")[:80],
                     "target_id": str(sub(follow, "target").get("id_str")
                                      or "")[:64]})
        events.append(item)
    for dm in (payload.get("direct_message_events") or []):
        if not isinstance(dm, dict):
            continue
        msg = sub(dm, "message_create")
        item = ev("direct_message")
        item.update({"type": ("message.received" if str(dm.get("type")) ==
                              "MessageCreate" else "unknown"),
                     "verb": "dm",
                     "actor_id": str(msg.get("sender_id") or "")[:64],
                     "target_id": str(sub(msg, "target")
                                      .get("recipient_id") or "")[:64],
                     "text": str(sub(msg, "message_data").get("text")
                                 or "")[:500]})
        events.append(item)
    if not events:
        item = ev("unknown")
        item.update({"type": "unknown",
                     "raw_excerpt": json.dumps(payload,
                                               ensure_ascii=False)[:400]})
        events.append(item)
    return events


def _rate_ok(max_per_hour: int) -> bool:
    bucket = time.strftime("%Y%m%d%H")
    with closing(sqlite3.connect(CTX.data_path(STATE_DB),
                                 timeout=15)) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS rate("
                    " key TEXT, bucket TEXT, count INTEGER DEFAULT 0,"
                    " PRIMARY KEY(key, bucket))")
        row = con.execute("SELECT count FROM rate WHERE key=? AND bucket=?",
                          ["webhook", bucket]).fetchone()
        if int(row[0] or 0) >= max_per_hour:
            return False
        con.execute("INSERT INTO rate(key, bucket, count) VALUES(?,?,1) "
                    "ON CONFLICT(key, bucket) DO UPDATE SET count=count+1",
                    ["webhook", bucket])
    return True


def _dedupe_seen(body: str) -> bool:
    """X delivers at-least-once — identical bodies inside the dedupe
    window are dropped."""
    path = CTX.data_path("dedupe.jsonl")
    now = time.time()
    h = hashlib.sha256(body.encode("utf-8")).hexdigest()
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
    import pathlib
    pathlib.Path(tmp).replace(path)
    return seen


def _tasks_map() -> dict:
    """x_tasks_json secret: {event_type: {agent_id, task_name?, tree}} —
    per-event routing into REAL kernel tasks."""
    raw = _secret("x_tasks_json")
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _submit_for_event(ev: dict, payload_json: str) -> None:
    mapping = _tasks_map().get(ev["type"])
    if not isinstance(mapping, dict):
        mapping = _tasks_map().get("*")
    if not isinstance(mapping, dict) or not isinstance(mapping.get("tree"),
                                                       dict):
        return
    try:
        agent_id = int(mapping.get("agent_id") or _cfg("x_webhook_agent_id"))
    except (TypeError, ValueError):
        return
    repl = {"{{event_json}}": payload_json[:8000],
            "{{event_type}}": ev["type"],
            "{{event_text}}": ev.get("text") or "",
            "{{event_actor}}": ev.get("actor_id") or "",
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

    ok, detail = CTX.tasks_submit(agent_id, str(
        mapping.get("task_name") or f"X {ev['type']}")[:120],
        walk(mapping["tree"]))
    _audit("webhook_task", event_type=ev["type"], ok=bool(ok))
    _journal("task_trigger", event_type=ev["type"], ok=bool(ok),
             detail=str(detail)[:160])
    if not ok:
        CTX.log("warn", f"webhook task refused: {_scrub(detail)}")


def _max_per_hour() -> int:
    return _int_cfg("x_webhook_max_per_hour", DEFAULT_MAX_PER_HOUR, 1, 10000)


def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4: one Account Activity delivery. HONEST: this API is
    enterprise-only and most users never see a delivery. Fail-closed: no
    app_secret configured -> refused; bad/missing
    X-Twitter-Webhooks-Signature -> refused + audited."""
    global CTX
    CTX = ctx
    body = str(event.get("raw_text") or "")
    sig = (event.get("headers") or {}).get("x-twitter-webhooks-signature",
                                           "")
    err, pool = _accounts()
    if err:
        _emit("custom.x.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "x_accounts_json missing or invalid"})
        raise ValueError("401 refused: no account pool configured")
    secrets = [a["app_secret"] for a in pool.values() if a["app_secret"]]
    if not secrets:
        _emit("custom.x.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "no account has app_secret set (webhook-only "
                         "field, see the README)"})
        raise ValueError("401 refused: no app_secret configured — webhook "
                         "verification is fail-closed")
    reasons, verified = [], False
    for s in secrets:
        ok, reason = _verify_webhook_sig(body, s, sig)
        if ok:
            verified = True
            break
        reasons.append(reason)
    if not verified:
        _emit("custom.x.webhook.rejected_bad_hmac",
              {"ip": event.get("ip"),
               "reason": reasons[0] if reasons else "bad signature"})
        ctx.log("warn", "x webhook refused: X-Twitter-Webhooks-Signature "
                        f"mismatch ({_scrub('; '.join(reasons))[:120]})")
        raise ValueError("401 refused: X-Twitter-Webhooks-Signature "
                         "mismatch")
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    matched_account = ""
    for_user = str(payload.get("for_user_id") or "").strip()
    for acc in pool.values():
        if acc["user_id"] and acc["user_id"] == for_user:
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
    _emit("custom.x.event",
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
    ctx.log("info", "x-connector loaded — OAuth 2.0 APIs, "
                    f"{len(pool)} account(s)"
                    + (f" ({sum(1 for a in pool.values() if a['connection_mode'] == 'dolphin')} "
                       "dolphin)" if pool else "")
                    + (f"; api-mode limit {state.get('limit')}/"
                       f"{state.get('count')} (policy "
                       f"{state.get('policy')})" if pool else "")
                    + ("" if not err else f"; {err}"))


def on_unload(ctx) -> None:
    _disconnect()
    ctx.log("info", "x-connector unloaded — cached token dropped")


# ------------------------------------------------------------------- actions
def _run_op(op, params: dict, run_ctx: dict) -> tuple[bool, str]:
    if CTX is None:
        return False, "plugin context is not initialized"
    account, transport, err = _connect(params)
    if err:
        return False, _scrub(err)
    try:
        return op(params, run_ctx, account, transport)
    finally:
        _disconnect()


def _run_social(op: str, params: dict, run_ctx: dict) -> tuple[bool, str]:
    return _run_op(lambda p, rc, a, t: _op_social(op, p, rc, a, t),
                   params, run_ctx)


def action_x_publish(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_publish`: {account?, text, media_media_ids?} — POST /2/tweets (api engine) or the x.com compose page over CDP (dolphin)."""
    return _run_social("x_publish", params, run_ctx)


def action_x_reply(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_reply`: {account?, text, in_reply_to_tweet_id} — POST /2/tweets with reply.in_reply_to_tweet_id (api engine)."""
    return _run_social("x_reply", params, run_ctx)


def action_x_media_upload(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_media_upload`: {account?, media_url|content_base64, media_type?, category?, alt_text?} — chunked INIT/APPEND/FINALIZE, binary APPEND rides the bridge -> {x.media}."""
    return _run_op(_op_media_upload, params, run_ctx)


def action_x_delete_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_delete_post`: {account?, tweet_id} — DELETE /2/tweets/:id (api) or the caret menu (dolphin)."""
    return _run_social("x_delete_post", params, run_ctx)


def action_x_like(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_like`: {account?, tweet_id} — POST /2/users/:id/likes (api) or the like anchor (dolphin)."""
    return _run_social("x_like", params, run_ctx)


def action_x_unlike(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_unlike`: {account?, tweet_id} — DELETE /2/users/:id/likes/:tweet_id (api) or unlike anchor (dolphin)."""
    return _run_social("x_unlike", params, run_ctx)


def action_x_retweet(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_retweet`: {account?, tweet_id} — POST /2/users/:id/retweets (api) or retweet anchor + confirm (dolphin)."""
    return _run_social("x_retweet", params, run_ctx)


def action_x_unretweet(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_unretweet`: {account?, tweet_id} — DELETE /2/users/:id/retweets/:tweet_id (api) or unretweet anchor (dolphin)."""
    return _run_social("x_unretweet", params, run_ctx)


def action_x_follow(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_follow`: {account?, target_user_id|target_username} — POST /2/users/:id/following (api) or profile page (dolphin)."""
    return _run_social("x_follow", params, run_ctx)


def action_x_unfollow(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_unfollow`: {account?, target_user_id|target_username} — DELETE /2/users/:id/following/:id (api) or unfollow + confirm sheet (dolphin)."""
    return _run_social("x_unfollow", params, run_ctx)


def action_x_read_user(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_read_user`: {account?, fields?} -> {x.user}."""
    return _run_op(_op_read_user, params, run_ctx)


def action_x_read_mentions(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_read_mentions`: {account?, max_results?, fields?} -> {x.mentions}."""
    return _run_op(_op_read_mentions, params, run_ctx)


def action_x_metrics(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_metrics`: {account?, tweet_id, fields?} -> {x.metrics}."""
    return _run_op(_op_metrics, params, run_ctx)


def action_x_refresh_token(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_refresh_token`: {account?} — force a refresh now."""
    return _run_op(_op_refresh_token, params, run_ctx)


def action_x_accounts(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_accounts`: pool status — flags only, no secrets; embeds the token_expires_at marker connector-guard 1.1 parses."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _op_accounts(params, run_ctx)


def action_x_events_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """`x_events_tail`: {n?} -> {x.events}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _op_events_tail(params, run_ctx)


CTX = None
