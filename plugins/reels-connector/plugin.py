# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — reels-connector: focused Instagram Reels work with a
per-account transport switch (Plugin API 1.4).

Two connection modes, chosen PER ACCOUNT in the `reels_accounts_json`
secret — never globally:

    direct   — plain HTTPS to graph.facebook.com (Instagram API with
               Facebook Login — the ONLY path with likes) or
               graph.instagram.com through ctx.http. Business/creator
               accounts only: a personal account NEVER runs direct
               (structured PERSONAL_ACCOUNT_REQUIRES_DOLPHIN refusal).
    dolphin  — the same operations routed through the local bridge sidecar
               (plugins/reels-connector/bridge/): the bridge resolves the
               account's Dolphin Anty profile, performs the call THROUGH
               THAT PROFILE'S PROXY (IP consistency) and can drive
               instagram.com pages over CDP. Personal accounts and account
               pools live here.

Uniform contract: both transports implement the same
connect / execute / disconnect seam — callers never learn which mode is
in play.

THE REELS PUBLISHING FLOW, strictly per the TZ: create container (POST
/{ig-user-id}/media, media_type=REELS) -> poll status_code until
FINISHED -> publish (POST /{ig-user-id}/media_publish). Skipping the
poll is the single most common cause of error 9007 ("container not
ready") — the connector ALWAYS polls. Quota refusals map to structured
codes read from the Graph answer: subcode 2207042 (code 9) ->
PUBLISH_LIMIT_24H, subcode 51 -> PUBLISH_LIMIT_50, and
content_publishing_limit is read from the ACTUAL response
(reels_publishing_limit).

LIKES per the TZ: POST /{media-id}/likes (and /{comment-id}/likes) are
supported for Reels, feed posts and carousels — but ONLY through the
Instagram API with Facebook Login. An account on the Instagram Login
path that asks for a like gets LIKES_REQUIRE_FACEBOOK_LOGIN, never a
fake failure.

Rate guards (local, per account, in the fs jail):
    - hourly call budget (default 200 — the platform-wide per-user
      ceiling), refused locally BEFORE Meta refuses for real;
    - Graph throttle codes (4 / 17 / 32 / 613) get exponential backoff on
      READS only — WRITES refuse loudly on the first hit (a blind
      publish retry would double-post).

Inbound (ingest door, API 1.4): webhooks on the `media`, `comments` and
`mentions` fields are verified fail-closed against the account's
app_secret (X-Hub-Signature-256 = sha256 HMAC of the raw body), parsed
into the canonical AgentEvent schema (a media event counts as
reels.published only when the payload really says REELS; everything
unknown becomes type "unknown" WITHOUT crashing) and journalled; an
optional per-event tree map triggers REAL kernel tasks.

Security posture:
  - tokens live only in the Fernet-encrypted `reels_accounts_json`
    secret (plus the fs-jail refresh cache) and are scrubbed from every
    error, log and journal line;
  - dolphin mode stores NO proxy credentials: proxies belong to the
    Dolphin profile config, the bridge reads them from Anty at call time;
  - hosts are FIXED per login path — a prompt-injected tree cannot aim
    tokens anywhere else.

Plugin-to-plugin rule of the pack: no plugin imports another plugin.
Composition happens in trees; reels_accounts that ride Dolphin profiles
use the dolphin-connector plugin (namespace "reels") and the bridge
sidecar shipped next to this file.
"""
import hashlib
import hmac
import json
import sqlite3
import threading
import time
import urllib.parse
from contextlib import closing

CTX = None

HOST_FB = "graph.facebook.com"               # Instagram API with Facebook Login
HOST_IG = "graph.instagram.com"              # Instagram API with Instagram Login
DEFAULT_VERSION = "v27.0"                    # current per Meta changelog
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8081"

EVENTS_JOURNAL = "events.jsonl"
STATE_DB = "state.db"
JOURNAL_LINE_CAP = 3000
DEDUPE_H = 1                                 # identical-body window (hours)
DEFAULT_MAX_PER_HOUR = 60
DEFAULT_CALLS_PER_HOUR = 200
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)             # exponential ladder, READS only
RATE_ERROR_CODES = {4, 17, 32, 613}          # Graph API throttle codes
MAX_ACCOUNTS = 50
DEFAULT_POLL_S = 10
DEFAULT_POLL_TIMEOUT_S = 300
TOKEN_MARGIN_S = 3600                        # consider cached tokens stale 1h early
DEFAULT_TOKEN_TTL_S = 60 * 86400             # long-lived tokens last ~60 days

MEDIA_FIELDS = ("id,caption,media_type,media_product_type,permalink,timestamp,"
                "like_count,comments_count,thumbnail_url")
COMMENT_FIELDS = "id,text,timestamp,username,like_count,replies{id,text}"
DEFAULT_REELS_METRICS = ("plays,likes,comments,saved,shares,"
                         "total_interactions")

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


def _version() -> str:
    v = _cfg("api_version", DEFAULT_VERSION)
    return v if v.startswith("v") else f"v{v}"


def _bridge_url() -> str:
    base = _cfg("bridge_url", DEFAULT_BRIDGE_URL).rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    return base


def _int_cfg(key: str, default: int, lo: int = 1, hi: int = 1_000_000) -> int:
    try:
        return max(lo, min(hi, int(float(_cfg(key, str(default))))))
    except (TypeError, ValueError):
        return default


def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — tests patch this; production goes through
    ctx.http (host allowlist enforced by the kernel)."""
    return CTX.http(method, url, headers=headers or {}, body=body, timeout=15.0)


def _tokens() -> list[str]:
    """Every credential that must never appear in an output string."""
    out = []
    for acc in (_accounts()[1] or {}).values():
        for key in ("access_token", "app_secret", "app_id"):
            val = str((acc or {}).get(key) or "")
            if val:
                out.append(val)
    bridge = _secret("reels_bridge_token")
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
    """(error, pool) — the admin-edited reels_accounts_json secret:
    {key: {connection_mode, login_path, account_type, access_token,
           ig_user_id, app_secret, app_id, facebook_page_id,
           profile_id}}."""
    raw = _secret("reels_accounts_json")
    if not raw:
        return ("BAD_CONFIG: no reels_accounts_json secret — fill the "
                "account pool on the Plugins page (see the plugin README "
                "for the JSON shape)", {})
    try:
        data = json.loads(raw)
    except ValueError:
        return ("BAD_CONFIG: reels_accounts_json is not valid JSON", {})
    if not isinstance(data, dict) or not data:
        return ("BAD_CONFIG: reels_accounts_json must be a non-empty object "
                "of account entries", {})
    pool = {}
    for key, val in list(data.items())[:MAX_ACCOUNTS]:
        if not isinstance(val, dict):
            continue
        acc = {
            "key": str(key)[:64],
            "connection_mode":
                str(val.get("connection_mode") or "direct").strip().lower(),
            "login_path":
                str(val.get("login_path") or "facebook_login").strip().lower(),
            "account_type":
                str(val.get("account_type") or "creator").strip().lower(),
            "access_token": str(val.get("access_token") or "").strip(),
            "ig_user_id": str(val.get("ig_user_id") or "").strip(),
            "app_secret": str(val.get("app_secret") or "").strip(),
            "app_id": str(val.get("app_id") or "").strip(),
            "facebook_page_id":
                str(val.get("facebook_page_id") or "").strip(),
            "profile_id": str(val.get("profile_id") or "").strip(),
        }
        if acc["connection_mode"] not in ("direct", "dolphin"):
            acc["connection_mode"] = "direct"
        if acc["login_path"] not in ("facebook_login", "instagram_login"):
            acc["login_path"] = "facebook_login"
        if acc["account_type"] not in ("business", "creator", "personal"):
            acc["account_type"] = "creator"
        pool[acc["key"]] = acc
    if not pool:
        return ("BAD_CONFIG: reels_accounts_json has no valid account "
                "entries", {})
    return "", pool


def _pick_account(params: dict, pool: dict) -> tuple[dict, str]:
    asked = str(params.get("account") or "").strip()
    if asked:
        if asked not in pool:
            return {}, (f"BAD_CONFIG: account '{asked[:40]}' is not in "
                        "reels_accounts_json — known: "
                        + ", ".join(list(pool)[:10]))
        return pool[asked], ""
    first = next(iter(pool))
    return pool[first], ""


def _api_host(account: dict) -> str:
    return HOST_FB if account["login_path"] == "facebook_login" else HOST_IG


# ---------------------------------------------- direct-mode pool validation
def _direct_limit_state(pool: dict) -> dict:
    """(count of direct accounts, limit, policy) — the built-in rule that
    keeps 'direct' for ONE trusted creator account and pushes pools
    (and every personal account) to dolphin."""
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
    """(token, expires_at) from the fs-jail refresh cache; '' when absent."""
    if CTX is None:
        return "", 0.0
    try:
        with _token_db() as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL)")
            row = con.execute("SELECT token, expires FROM tokens WHERE key=?",
                              [f"reels:{account_key}"]).fetchone()
            if row and float(row[1] or 0) > time.time() + TOKEN_MARGIN_S:
                return str(row[0] or ""), float(row[1])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass
    return "", 0.0


def _store_cached_token(account_key: str, token: str, ttl_s: float) -> None:
    if CTX is None or not token:
        return
    try:
        with _token_db() as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL)")
            con.execute("INSERT INTO tokens(key, token, expires) VALUES(?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET token=excluded.token,"
                        " expires=excluded.expires",
                        [f"reels:{account_key}", token,
                         time.time() + max(60.0, float(ttl_s))])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass


def _cached_tokens() -> list[str]:
    """All cached tokens, for scrubbing."""
    if CTX is None:
        return []
    try:
        with _token_db() as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS tokens("
                        " key TEXT PRIMARY KEY, token TEXT, expires REAL)")
            rows = con.execute("SELECT token FROM tokens").fetchall() or []
            return [str(r[0]) for r in rows if r and r[0]]
    except Exception:  # noqa: BLE001
        return []


def _effective_token(account: dict) -> str:
    """The secret token unless a fresher long-lived one sits in the cache
    (written by reels_refresh_token)."""
    cached, _ = _cached_token(account["key"])
    return cached or account["access_token"]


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
    """Fixed Graph hosts through ctx.http — the host follows the account's
    login path, nothing else is reachable."""

    kind = "direct"

    def __init__(self, account: dict):
        self.account = account

    def graph_call(self, method: str, path: str, *, query=None,
                   form=None, json_body=None) -> dict:
        host = _api_host(self.account)
        url = f"https://{host}/{_version()}/{str(path).lstrip('/')}"
        params = dict(query or {})
        params.pop("access_token", None)      # token injected below, once
        if form is not None:
            form = dict(form)
            form.pop("access_token", None)
        if json_body is not None:
            params.setdefault("access_token", _current_token())
        if form is not None or json_body is None:
            params.setdefault("access_token", _current_token())
        url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": f"Bearer {_current_token()}"}
        body = None
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
            body = urllib.parse.urlencode(form)
        elif json_body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(json_body, ensure_ascii=False)
        return _http(method.upper(), url, headers=headers, body=body)


class DolphinTransport:
    """Graph THROUGH the account's Dolphin profile proxy — the loopback
    bridge sidecar does the proxied call (and can drive instagram.com
    pages over CDP). No proxy data is stored here: the bridge resolves it
    from the Anty profile at call time."""

    kind = "dolphin"

    def __init__(self, account: dict):
        self.account = account

    def _bridge_post(self, endpoint: str, payload: dict) -> dict:
        url = f"{_bridge_url()}{endpoint}"
        headers = {"Content-Type": "application/json"}
        token = _secret("reels_bridge_token")
        if token:
            headers["X-Bridge-Token"] = token
        return _http("POST", url, headers=headers,
                     body=json.dumps(payload, ensure_ascii=False))

    def graph_call(self, method: str, path: str, *, query=None,
                   form=None, json_body=None) -> dict:
        params = dict(query or {})
        if form is not None:
            params.update(form)
        if json_body is not None:
            params["__json__"] = json_body
        params["__token__"] = _current_token()
        resp = self._bridge_post("/graph", {
            "method": method.upper(), "path": str(path).lstrip("/"),
            "version": _version(), "params": params,
            "login_path": self.account.get("login_path"),
            "profile_id": self.account.get("profile_id"),
        })
        if resp.get("error") and not resp.get("status"):
            return {"ok": False, "status": 0, "data": None,
                    "error": (
                        "DOLPHIN_UNAVAILABLE: the Reels bridge sidecar is "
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
                             "reels_bridge_token secret and "
                             "TARELGO_BRIDGE_TOKEN env of the bridge)",
                    "text": ""}
        return {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
                "data": data, "text": str(resp.get("text") or ""),
                "error": ""}


def _current_token() -> str:
    return globals().get("_ACTIVE_TOKEN", "")


def _connect(params: dict) -> tuple[dict, object, str]:
    """connect(): validate config, apply the personal-account rule and the
    direct-mode pool rule, select the transport by the account's
    connection_mode. Returns (account, transport, error)."""
    err, pool = _accounts()
    if err:
        return {}, None, err
    account, err = _pick_account(params, pool)
    if err:
        return {}, None, err
    # TZ rule: personal accounts have no official Reels rights — they
    # belong in dolphin mode, no policy can override that.
    if (account["connection_mode"] == "direct"
            and account["account_type"] == "personal"):
        _journal("personal_account_refused", account=account["key"])
        _emit("custom.reels.refused",
              {"code": "PERSONAL_ACCOUNT_REQUIRES_DOLPHIN",
               "account": account["key"]})
        return {}, None, (
            f"PERSONAL_ACCOUNT_REQUIRES_DOLPHIN: account "
            f"'{account['key']}' is a personal Instagram account — the "
            "official API offers it no Reels publishing, likes or comment "
            "management. Set account_type to business/creator only if the "
            "account really converted, or switch this account to "
            "connection_mode=dolphin (Dolphin Anty profile)")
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
            _emit("custom.reels.refused",
                  {"code": "DIRECT_MODE_LIMIT", "account": account["key"]})
            return {}, None, msg
        if not account["access_token"] and not _cached_token(account["key"])[0]:
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has "
                              "no access_token — a long-lived Instagram "
                              "token is required for direct mode")
        if not account["ig_user_id"]:
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has "
                              "no ig_user_id — the numeric Instagram "
                              "account id (17841...) is required")
        if state["over_limit"]:
            CTX.log("warn", f"direct-mode over limit ({state['count']}/"
                            f"{state['limit']}) on account "
                            f"'{account['key']}' — policy=warn, proceeding")
        globals()["_ACTIVE_TOKEN"] = _effective_token(account)
        return account, DirectTransport(account), ""
    # dolphin mode
    if not account["profile_id"]:
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' is in "
                          "dolphin mode but has no profile_id — set the "
                          "Dolphin Anty profile id (see the "
                          "dolphin-connector plugin, "
                          "dolphin_ensure_account_profile with "
                          "namespace=reels)")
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
               period_s: int) -> bool:
    """Sliding-window budget counter in the fs jail."""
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


def _hourly_ok(account_key: str) -> bool:
    cap = _int_cfg("calls_per_hour", DEFAULT_CALLS_PER_HOUR)
    return _budget_ok("hourly", account_key, cap, 3600)


# --------------------------------------------------- graph call + backoff
def _parse_graph(resp: dict) -> dict:
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "text": str(resp.get("text") or ""), "error": "",
           "rate_limited": False, "code": 0, "subcode": 0}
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
        return out
    gerr = (out["data"] or {}).get("error") if isinstance(out["data"], dict) \
        else None
    code = int((gerr or {}).get("code") or 0)
    subcode = int((gerr or {}).get("error_subcode") or 0)
    out["code"], out["subcode"] = code, subcode
    if out["status"] == 429 or code in RATE_ERROR_CODES:
        out["rate_limited"] = True
        out["error"] = _scrub("Graph API rate limit hit "
                              f"(code {code or '?'}, HTTP {out['status']}): "
                              f"{(gerr or {}).get('message') or text[:120]}")
    else:
        out["error"] = _scrub(f"Graph API error (HTTP {out['status']}, "
                              f"code {code or '?'}"
                              + (f", subcode {subcode}" if subcode else "")
                              + f"): {(gerr or {}).get('message') or text[:200]}")
    return out


def _publish_limit_error(parsed: dict) -> str:
    """Map the documented publishing-quota errors to structured codes
    (per the TZ: subcode 2207042 with code 9, and subcode 51)."""
    if parsed.get("code") == 2207042 or parsed.get("subcode") == 2207042:
        return ("PUBLISH_LIMIT_24H: the account hit its rolling 24-hour "
                "publishing quota — wait or read reels_publishing_limit "
                "for the exact quota window")
    if parsed.get("subcode") == 51:
        return ("PUBLISH_LIMIT_50: this publishing path allows 50 API "
                "publications per 24 h on this account — the limit is "
                "spent, check reels_publishing_limit")
    return ""


def _graph(transport, method: str, path: str, *, query=None, form=None,
           json_body=None) -> dict:
    """execute(): one Graph call. READS back off exponentially on rate
    limits; WRITES never auto-retry (a blind publish retry would
    double-post)."""
    method = method.upper()
    attempt = 0
    while True:
        parsed = _parse_graph(transport.graph_call(
            method, path, query=query, form=form, json_body=json_body))
        if not parsed["rate_limited"]:
            return parsed
        attempt += 1
        if method != "GET" or attempt > len(BACKOFF_S):
            return parsed
        delay = BACKOFF_S[attempt - 1]
        CTX.log("warn", f"Graph rate limit — GET {str(path)[:60]} retry "
                        f"{attempt}/{len(BACKOFF_S)} in {delay:.0f}s")
        time.sleep(delay)


# -------------------------------------------------- container publish flow
def _container_error(parsed: dict) -> str:
    err = _publish_limit_error(parsed)
    if err:
        return err
    if parsed.get("code") == 9007:
        return ("CONTAINER_NOT_READY (9007): the container was published "
                "before processing finished — the connector always polls "
                "first, so this indicates an external call raced the "
                "connector; wait and retry media_publish")
    return ""


def _poll_container(transport, container_id: str) -> str:
    """Poll GET /{container}?fields=status_code,status until FINISHED.
    Returns '' when the container is ready, otherwise the structured
    error text."""
    interval = _int_cfg("container_poll_seconds", DEFAULT_POLL_S, 2, 120)
    timeout = _int_cfg("container_timeout_seconds", DEFAULT_POLL_TIMEOUT_S,
                       10, 86400)
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        parsed = _graph(transport, "GET", str(container_id),
                        query={"fields": "status_code,status"})
        if parsed["ok"]:
            data = parsed.get("data") or {}
            code = str(data.get("status_code") or "").upper()
            if code == "FINISHED":
                return ""
            if code == "ERROR":
                return ("CONTAINER_FAILED: the container was rejected "
                        f"by Instagram — {str(data.get('status') or '')[:200]}")
            last = f"status_code={code or '?'}"
        else:
            err = _container_error(parsed)
            if err:
                return err
            last = parsed["error"][:120]
        time.sleep(interval)
    return (f"CONTAINER_TIMEOUT: the container {str(container_id)[:40]} "
            f"did not reach FINISHED within "
            f"{_int_cfg('container_timeout_seconds', DEFAULT_POLL_TIMEOUT_S)}s "
            f"(last: {last})")


def _op_publish(params: dict, run_ctx: dict, account: dict,
                transport) -> tuple[bool, str]:
    if not _hourly_ok(account["key"]):
        return False, (f"RATE_BUDGET_EXCEEDED: the hourly call budget for "
                       f"account '{account['key']}' is spent — the "
                       "platform-wide budget is around "
                       f"{_int_cfg('calls_per_hour', DEFAULT_CALLS_PER_HOUR)}"
                       "/hour; retry within the hour")
    video_url = str(params.get("video_url") or "").strip()
    caption = str(params.get("caption") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    cover_url = str(params.get("cover_url") or "").strip()
    share_to_feed = str(params.get("share_to_feed") or "") in ("1", "true", "yes")
    if not video_url:
        return False, "BAD_CONFIG: video_url is required for a Reel"
    form = {"media_type": "REELS", "video_url": video_url,
            "caption": caption,
            "share_to_feed": "true" if share_to_feed else "false"}
    if cover_url:
        form["cover_url"] = cover_url
    created = _graph(transport, "POST", f"{account['ig_user_id']}/media",
                     form=form)
    if not created["ok"]:
        return False, _container_error(created) or created["error"]
    container_id = str((created.get("data") or {}).get("id") or "").strip()
    if not container_id:
        return False, _scrub("Graph answered without a container id: "
                             f"{created['text'][:120]}")
    err = _poll_container(transport, container_id)
    if err:
        return False, err
    published = _graph(transport, "POST",
                       f"{account['ig_user_id']}/media_publish",
                       form={"creation_id": container_id})
    if not published["ok"]:
        return False, _container_error(published) or published["error"]
    media_id = str((published.get("data") or {}).get("id") or "").strip()
    permalink = ""
    if media_id:
        got = _graph(transport, "GET", media_id,
                     query={"fields": "permalink"})
        permalink = str((got.get("data") or {}).get("permalink") or "")
    try:
        run_ctx.setdefault("vars", {})["reels"] = {
            "post": {"media_id": media_id, "container_id": container_id,
                     "permalink": permalink, "account": account["key"]}}
    except Exception:  # noqa: BLE001
        pass
    _journal("published", account=account["key"], media_id=media_id[:64])
    _emit("custom.reels.post", {"account": account["key"],
                                "media_id": media_id[:64]})
    detail = f"Reel published on account {account['key']}: {media_id}"
    if permalink:
        detail += f" — {permalink}"
    return True, detail


# ------------------------------------------------------------- read ops
def _op_read_reels(params, run_ctx, account, transport):
    if not _hourly_ok(account["key"]):
        return False, (f"RATE_BUDGET_EXCEEDED: the hourly call budget for "
                       f"account '{account['key']}' is spent")
    try:
        limit = max(1, min(50, int(params.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    parsed = _graph(transport, "GET", f"{account['ig_user_id']}/media",
                    query={"fields": MEDIA_FIELDS, "limit": limit * 3})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = (parsed.get("data") or {}).get("data") or []
    if not isinstance(rows, list):
        rows = []
    # /media has no server-side product-type filter — filter client-side,
    # honestly, on the media_product_type field Meta returns
    reels = [r for r in rows
             if str((r or {}).get("media_product_type") or "") == "REELS"]
    reels = reels[:limit]
    try:
        run_ctx.setdefault("vars", {})["reels"] = {"media": reels}
    except Exception:  # noqa: BLE001
        pass
    return True, f"{len(reels)} reel(s) read from {account['key']}"


def _op_read_comments(params, run_ctx, account, transport):
    media_id = str(params.get("media_id") or "").strip()
    if not media_id:
        return False, "BAD_CONFIG: media_id is required"
    try:
        limit = max(1, min(100, int(params.get("limit") or 25)))
    except (TypeError, ValueError):
        limit = 25
    parsed = _graph(transport, "GET", f"{media_id}/comments",
                    query={"fields": COMMENT_FIELDS, "limit": limit})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = (parsed.get("data") or {}).get("data") or []
    try:
        run_ctx.setdefault("vars", {})["reels"] = {"comments": rows}
    except Exception:  # noqa: BLE001
        pass
    return True, f"{len(rows)} comment(s) read from media {media_id[:40]}"


def _op_reply_comment(params, run_ctx, account, transport):
    comment_id = str(params.get("comment_id") or "").strip()
    message = str(params.get("message") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not comment_id or not message:
        return False, ("BAD_CONFIG: comment_id and message are required "
                       "({text} carries the run draft)")
    parsed = _graph(transport, "POST", f"{comment_id}/replies",
                    form={"message": message})
    if not parsed["ok"]:
        return False, parsed["error"]
    reply_id = str((parsed.get("data") or {}).get("id") or "")
    _journal("replied", account=account["key"], comment_id=comment_id[:64])
    return True, f"reply posted to comment {comment_id[:40]}: {reply_id[:40]}"


def _op_hide_comment(params, run_ctx, account, transport):
    comment_id = str(params.get("comment_id") or "").strip()
    if not comment_id:
        return False, "BAD_CONFIG: comment_id is required"
    hide = str(params.get("hide") or "true") in ("1", "true", "yes")
    parsed = _graph(transport, "POST", f"{comment_id}/hides",
                    form={"hide": "true" if hide else "false"})
    if not parsed["ok"]:
        return False, parsed["error"]
    return True, (f"comment {comment_id[:40]} "
                  f"{'hidden' if hide else 'unhidden'}")


def _op_delete_comment(params, run_ctx, account, transport):
    comment_id = str(params.get("comment_id") or "").strip()
    if not comment_id:
        return False, "BAD_CONFIG: comment_id is required"
    parsed = _graph(transport, "DELETE", str(comment_id))
    if not parsed["ok"]:
        return False, parsed["error"]
    _journal("comment_deleted", account=account["key"],
             comment_id=comment_id[:64])
    return True, f"comment {comment_id[:40]} deleted"


# ------------------------------------------------------------------- likes
def _require_facebook_login(account: dict, op: str) -> str:
    """The TZ rule: likes exist ONLY on the Instagram API with Facebook
    Login. Anything else -> the structured refusal, never a fake result."""
    if account["login_path"] != "facebook_login":
        _journal("likes_refused", account=account["key"], op=op,
                 login_path=account["login_path"])
        _emit("custom.reels.refused",
              {"code": "LIKES_REQUIRE_FACEBOOK_LOGIN", "op": op,
               "account": account["key"]})
        return (f"LIKES_REQUIRE_FACEBOOK_LOGIN: '{op}' exists only on the "
                "Instagram API with FACEBOOK Login — account "
                f"'{account['key']}' uses login_path="
                f"'{account['login_path']}'. Switch the account's "
                "login_path to facebook_login (a Facebook Page-linked "
                "business/creator account) or perform likes in "
                "connection_mode=dolphin")
    return ""


def _op_like(params, run_ctx, account, transport):
    err = _require_facebook_login(account, "like")
    if err:
        return False, err
    if not _hourly_ok(account["key"]):
        return False, (f"RATE_BUDGET_EXCEEDED: the hourly call budget for "
                       f"account '{account['key']}' is spent")
    media_id = str(params.get("media_id") or "").strip()
    if not media_id:
        return False, "BAD_CONFIG: media_id is required"
    parsed = _graph(transport, "POST", f"{media_id}/likes")
    if not parsed["ok"]:
        return False, parsed["error"]
    _journal("liked", account=account["key"], media_id=media_id[:64])
    return True, f"Reel {media_id[:40]} liked"


def _op_unlike(params, run_ctx, account, transport):
    err = _require_facebook_login(account, "unlike")
    if err:
        return False, err
    if not _hourly_ok(account["key"]):
        return False, (f"RATE_BUDGET_EXCEEDED: the hourly call budget for "
                       f"account '{account['key']}' is spent")
    media_id = str(params.get("media_id") or "").strip()
    if not media_id:
        return False, "BAD_CONFIG: media_id is required"
    parsed = _graph(transport, "DELETE", f"{media_id}/likes")
    if not parsed["ok"]:
        return False, parsed["error"]
    _journal("unliked", account=account["key"], media_id=media_id[:64])
    return True, f"like removed from Reel {media_id[:40]}"


def _op_like_comment(params, run_ctx, account, transport):
    err = _require_facebook_login(account, "like_comment")
    if err:
        return False, err
    if not _hourly_ok(account["key"]):
        return False, (f"RATE_BUDGET_EXCEEDED: the hourly call budget for "
                       f"account '{account['key']}' is spent")
    comment_id = str(params.get("comment_id") or "").strip()
    if not comment_id:
        return False, "BAD_CONFIG: comment_id is required"
    parsed = _graph(transport, "POST", f"{comment_id}/likes")
    if not parsed["ok"]:
        return False, parsed["error"]
    _journal("comment_liked", account=account["key"],
             comment_id=comment_id[:64])
    return True, f"comment {comment_id[:40]} liked"


# ----------------------------------------------------------- metrics/limits
def _op_metrics(params, run_ctx, account, transport):
    media_id = str(params.get("media_id") or "").strip()
    if not _hourly_ok(account["key"]):
        return False, (f"RATE_BUDGET_EXCEEDED: the hourly call budget for "
                       f"account '{account['key']}' is spent")
    if not media_id:
        return False, ("BAD_CONFIG: media_id is required — Reels insights "
                       "are per-media (account-level Reels metrics do not "
                       "exist)")
    metrics = str(params.get("metrics") or DEFAULT_REELS_METRICS).strip()
    parsed = _graph(transport, "GET", f"{media_id}/insights",
                    query={"metric": metrics, "period": "lifetime"})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = (parsed.get("data") or {}).get("data") or []
    try:
        run_ctx.setdefault("vars", {})["reels"] = {"metrics": rows}
    except Exception:  # noqa: BLE001
        pass
    names = ", ".join(str((r or {}).get("name") or "") for r in rows[:6])
    return True, f"{len(rows)} metric(s) for {media_id[:40]}: {names}"


def _op_publishing_limit(params, run_ctx, account, transport):
    """The TZ requirement: do NOT hardcode 100 or 50 — READ
    content_publishing_limit and report the ACTUAL quota from the
    response."""
    parsed = _graph(transport, "GET",
                    f"{account['ig_user_id']}/content_publishing_limit")
    if not parsed["ok"]:
        return False, parsed["error"]
    data = parsed.get("data") or {}
    # unwrap the Graph envelope first, then the bare-object / one-row-list
    # shapes the endpoint is seen to answer with
    if isinstance(data, dict) and isinstance(data.get("data"), (dict, list)):
        data = data["data"]
    if isinstance(data, list) and data and isinstance(data[0], dict):
        data = data[0]
    out = {"quota_total": data.get("quota_total"),
           "quota_usage": data.get("quota_usage"),
           "call_count": data.get("call_count"),
           "expires_in": data.get("expires_in"),
           "config_id": data.get("config_id")}
    try:
        run_ctx.setdefault("vars", {})["reels"] = {"publishing_limit": out}
    except Exception:  # noqa: BLE001
        pass
    return True, (f"publishing quota (from the live response): "
                  f"total={out.get('quota_total')} "
                  f"used={out.get('quota_usage')}")


def _op_refresh_token(params, run_ctx, account, transport):
    """Long-lived token refresh + fs-jail cache. FB Login path: the
    fb_exchange_token exchange (needs app_id + app_secret). IG Login
    path: ig_refresh_token."""
    if account["login_path"] == "facebook_login":
        if not account["app_id"] or not account["app_secret"]:
            return False, ("BAD_CONFIG: the FB Login exchange needs app_id "
                           "and app_secret on the account entry "
                           "(grant_type=fb_exchange_token)")
        parsed = _graph(transport, "GET", "oauth/access_token",
                        query={"grant_type": "fb_exchange_token",
                               "client_id": account["app_id"],
                               "client_secret": account["app_secret"],
                               "fb_exchange_token": _effective_token(account)})
        if not parsed["ok"]:
            return False, parsed["error"]
        data = parsed.get("data") or {}
        token = str(data.get("access_token") or "").strip()
        ttl = float(data.get("expires_in") or DEFAULT_TOKEN_TTL_S)
    else:
        parsed = _graph(transport, "GET", "refresh_access_token",
                        query={"grant_type": "ig_refresh_token"})
        if not parsed["ok"]:
            return False, parsed["error"]
        data = parsed.get("data") or {}
        token = str(data.get("access_token") or "").strip()
        ttl = float(data.get("expires_in") or DEFAULT_TOKEN_TTL_S)
    if not token:
        return False, _scrub("refresh answered without a token: "
                             f"{parsed['text'][:120]}")
    _store_cached_token(account["key"], token, ttl)
    _journal("token_refreshed", account=account["key"],
             ttl_days=round(ttl / 86400, 1))
    return True, (f"long-lived token cached for account "
                  f"'{account['key']}' (~{round(ttl / 86400, 1)} days)")


# ----------------------------------------------------------------- webhook
def _verify_sig(body: str, app_secret: str, sig_header: str) -> bool:
    provided = (sig_header or "").strip()
    if provided.lower().startswith("sha256="):
        provided = provided[7:].strip()
    if not provided or not app_secret:
        return False
    expected = hmac.new(app_secret.encode(), body.encode(),
                        hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided.lower(), expected)


def _agent_event(payload: dict, account_id: str) -> list[dict]:
    """Canonical AgentEvent list from one webhook payload (object=
    instagram, fields media/comments/mentions). Unknown shapes become
    type 'unknown' — the parser NEVER raises, per the spec."""
    events: list[dict] = []
    obj = str(payload.get("object") or "unknown")
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "")[:64]
        base = {"provider": "reels", "object": obj,
                "account_id": account_id, "entry_id": entry_id,
                "field": "", "verb": "", "actor_id": "", "actor_name": "",
                "target_id": "", "text": "", "ts": now, "raw_excerpt": ""}
        for change in entry.get("changes") or []:
            if not isinstance(change, dict):
                continue
            ev = dict(base)
            ev["field"] = str(change.get("field") or "")[:40]
            value = change.get("value")
            if not isinstance(value, dict):
                ev.update({"type": "unknown",
                           "raw_excerpt": json.dumps(change,
                                                     ensure_ascii=False)[:400]})
                events.append(ev)
                continue
            verb = str(value.get("verb") or "").lower()
            ev["verb"] = verb[:24]
            frm = value.get("from") if isinstance(value.get("from"), dict) else {}
            ev["actor_id"] = str(frm.get("id") or value.get("from") or "")[:64]
            ev["actor_name"] = str(frm.get("username")
                                   or frm.get("name") or "")[:80]
            field = ev["field"]
            if field == "media":
                product = str(value.get("media_product_type") or "").upper()
                if product == "REELS" or "reel" in str(
                        value.get("permalink") or "").lower():
                    ev["type"] = "reels.published"
                    ev["target_id"] = str(value.get("media_id")
                                          or value.get("id") or "")[:64]
                else:
                    ev["type"] = "unknown"
                    ev["raw_excerpt"] = json.dumps(value,
                                                   ensure_ascii=False)[:400]
            elif field == "comments":
                ev["type"] = ("comment.created" if verb in ("add", "")
                              else "comment.updated" if verb == "edited"
                              else "comment.removed")
                ev["text"] = str(value.get("text") or "")[:500]
                ev["target_id"] = str(value.get("media_id") or "")[:64]
                ev["comment_id"] = str(value.get("id") or "")[:64]
            elif field == "mentions":
                ev["type"] = "mention.created"
                ev["target_id"] = str(value.get("media_id")
                                      or value.get("id") or "")[:64]
                ev["comment_id"] = str(value.get("comment_id") or "")[:64]
            else:
                ev["type"] = "unknown"
                ev["raw_excerpt"] = json.dumps(value,
                                               ensure_ascii=False)[:400]
            events.append(ev)
        if not entry.get("changes"):
            ev = dict(base)
            ev["type"] = "unknown"
            ev["raw_excerpt"] = json.dumps(entry, ensure_ascii=False)[:400]
            events.append(ev)
    return events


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
    """reels_tasks_json secret: {event_type: {agent_id, task_name?, tree}} —
    per-event routing into REAL kernel tasks."""
    raw = _secret("reels_tasks_json")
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
    name = str(mapping.get("task_name") or f"Reels {ev['type']}")[:120]
    ok, detail = CTX.tasks_submit(agent_id, name, tree)
    _journal("task_trigger", event_type=ev["type"], ok=bool(ok),
             detail=str(detail)[:160])
    if not ok:
        CTX.log("warn", f"webhook task refused: {_scrub(detail)}")


def _max_per_hour() -> int:
    return _int_cfg("webhook_max_per_hour", DEFAULT_MAX_PER_HOUR, 1, 10000)


def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4: one Reels webhook delivery. Fail-closed: no
    app_secret configured -> refused; bad/missing X-Hub-Signature-256 ->
    refused + audited. The GET hub.challenge handshake happens once on the
    bridge sidecar (the kernel door is POST-only) — see the README."""
    global CTX
    CTX = ctx
    body = str(event.get("raw_text") or "")
    sig = (event.get("headers") or {}).get("x-hub-signature-256", "")
    err, pool = _accounts()
    if err:
        _emit("custom.reels.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "reels_accounts_json missing or invalid"})
        raise ValueError("401 refused: no app secrets configured")
    secrets = [a["app_secret"] for a in pool.values() if a["app_secret"]]
    if not secrets:
        _emit("custom.reels.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "no account has app_secret set"})
        raise ValueError("401 refused: no app_secret configured — "
                         "webhook verification is fail-closed")
    matched_account = ""
    if not any(_verify_sig(body, s, sig) for s in secrets):
        _emit("custom.reels.webhook.rejected_bad_hmac",
              {"ip": event.get("ip"), "reason": "bad or missing signature"})
        ctx.log("warn", "reels webhook refused: X-Hub-Signature-256 "
                        "mismatch")
        raise ValueError("401 refused: X-Hub-Signature-256 mismatch")
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    # match the entry id to an account ig_user_id for attribution
    entry_ids = [str((e or {}).get("id") or "")
                 for e in (payload.get("entry") or [])
                 if isinstance(e, dict)]
    for acc in pool.values():
        if acc["ig_user_id"] and acc["ig_user_id"] in entry_ids:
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
                 field=ev["field"], actor=ev["actor_id"],
                 target=ev["target_id"], text=ev["text"][:160])
    _emit("custom.reels.event",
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
    ctx.log("info", "reels-connector loaded — Graph API "
                    f"{_version()}, {len(pool)} account(s)"
                    + (f" ({sum(1 for a in pool.values() if a['connection_mode'] == 'dolphin')} "
                       "dolphin)" if pool else "")
                    + ("; direct-mode limit "
                       f"{state.get('limit')}/{state.get('count')} (policy "
                       f"{state.get('policy')})" if pool else "")
                    + ("" if not err else f"; {err}"))


def on_unload(ctx) -> None:
    _disconnect()
    ctx.log("info", "reels-connector unloaded — cached token dropped")


# ------------------------------------------------------------------- actions
def _run_op(op, params: dict, run_ctx: dict) -> tuple[bool, str]:
    account, transport, err = _connect(params)
    if err:
        return False, _scrub(err)
    try:
        return op(params, run_ctx, account, transport)
    finally:
        _disconnect()


def action_reels_publish(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_publish`: {account?, video_url, caption,
    cover_url?, share_to_feed?} — the strict 3-step container flow."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_publish, params, run_ctx)


def action_reels_publishing_limit(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_publishing_limit`: {account?} — the ACTUAL quota."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_publishing_limit, params, run_ctx)


def action_reels_read_reels(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_read_reels`: {account?, limit?} -> {reels.media}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_reels, params, run_ctx)


def action_reels_read_comments(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_read_comments`: {media_id, limit?, account?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_comments, params, run_ctx)


def action_reels_reply_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_reply_comment`: {comment_id, message, account?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_reply_comment, params, run_ctx)


def action_reels_hide_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_hide_comment`: {comment_id, hide?, account?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_hide_comment, params, run_ctx)


def action_reels_delete_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_delete_comment`: {comment_id, account?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_delete_comment, params, run_ctx)


def action_reels_like(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_like`: {media_id, account?} — FB Login only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_like, params, run_ctx)


def action_reels_unlike(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_unlike`: {media_id, account?} — FB Login only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_unlike, params, run_ctx)


def action_reels_like_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_like_comment`: {comment_id, account?} — FB Login only."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_like_comment, params, run_ctx)


def action_reels_metrics(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_metrics`: {media_id, metrics?, account?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_metrics, params, run_ctx)


def action_reels_refresh_token(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_refresh_token`: {account?} — long-lived refresh."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_refresh_token, params, run_ctx)


def action_reels_accounts(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_accounts`: pool status — flags only, no tokens."""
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
            "login_path": acc["login_path"], "account_type": acc["account_type"],
            "token": bool(acc["access_token"]),
            "ig_user_id": acc["ig_user_id"],
            "app_secret": bool(acc["app_secret"]),
            "page_id": acc["facebook_page_id"],
            "profile_id": acc["profile_id"],
        }
        if acc["connection_mode"] == "dolphin":
            if bridge_ok is None:
                probe = _http("GET", f"{_bridge_url()}/health")
                bridge_ok = bool(probe.get("ok")) or bool(probe.get("status"))
            row["bridge"] = "up" if bridge_ok else "DOWN"
        rows.append(row)
    try:
        run_ctx.setdefault("vars", {})["reels"] = {
            "accounts": rows,
            "direct": {k: state[k] for k in
                       ("count", "limit", "policy", "over_limit")}}
    except Exception:  # noqa: BLE001
        pass
    summary = (f"{len(rows)} account(s); direct {state['count']}/"
               f"{state['limit']} (policy {state['policy']}"
               + (", OVER LIMIT" if state["over_limit"] else "") + ")")
    lines = [f"- {r['account']}: mode={r['mode']}, path={r['login_path']}, "
             f"type={r['account_type']}"
             + ("" if r["mode"] == "direct" else
                f", profile={r['profile_id'] or 'MISSING'}"
                + (f", bridge={r.get('bridge')}" if "bridge" in r else ""))
             + f", token={'yes' if r['token'] else 'NO'}"
             + f", ig_user_id={r['ig_user_id'] or '-'}"
             for r in rows]
    return True, summary + "\n" + "\n".join(lines)


def action_reels_events_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reels_events_tail`: {n?} -> {reels.events}."""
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
        run_ctx.setdefault("vars", {})["reels"] = {"events": rows}
    except Exception:  # noqa: BLE001
        pass
    lines = [f"{r.get('ts')} [{r.get('note')}] {r.get('type', '')}"
             f" {str(r.get('text', ''))[:60]}" for r in rows]
    return True, "\n".join(lines) or "no reels webhook events yet"


CTX = None
