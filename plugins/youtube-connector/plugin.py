# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — youtube-connector: YouTube Data API v3 with a per-account
transport switch and an honest local quota ledger (Plugin API 1.4).

Two connection modes, chosen PER ACCOUNT in the `yt_accounts_json` secret
— never globally:

    direct   — plain HTTPS to www.googleapis.com (YouTube Data API v3) and
               oauth2.googleapis.com (Google OAuth 2.0 token endpoint) via
               ctx.http. Reads, comments, moderation and metrics work here.
               Binary uploads do NOT: the kernel transport carries text
               only, so yt_publish_video refuses with
               VIDEO_UPLOAD_REQUIRES_BRIDGE (video bytes are fetched and
               streamed by the bridge via a resumable upload) and
               yt_set_thumbnail refuses with THUMBNAIL_REQUIRES_BRIDGE.
    dolphin  — the same operations routed through the local bridge sidecar
               (plugins/youtube-connector/bridge/): the bridge resolves the
               account's Dolphin Anty profile, performs the API calls
               THROUGH THAT PROFILE'S PROXY (IP consistency) and carries
               the binary work (resumable video upload, thumbnail bytes)
               plus CDP page jobs over youtube.com.

Uniform contract: both transports implement the same connect / execute /
disconnect seam — callers never learn which mode is in play.

Token lifecycle: Google access tokens live about one hour. The connector
refreshes them AUTOMATICALLY from the account's refresh_token (fs-jail
cache, refreshed inside the safety margin, plus ONE forced refresh+retry
when YouTube answers 401 invalid_credentials). `yt_refresh_token` forces
the refresh on demand and reports token_expires_at for connector-guard
expiry horizons.

Quota honesty: Google bills the YouTube Data API in fixed units per project
per day (official ceiling 10000; documented costs — videos.insert 1600,
thumbnails.set 50, search.list 100, the comment writes 50, plain list calls
1). The connector keeps a project-day ledger in the fs jail (yt_daily_units,
default 9500) and refuses BEFORE the call with QUOTA_BUDGET_EXCEEDED when
the documented cost would cross the budget; units are recorded only for
calls that actually reached Google — a locally refused write never consumes
its quota guess. The ledger resets at local midnight (project-local day).

Inbound (ingest door, API 1.4): PubSubHubbub delivers UNSIGNED ATOM feeds —
there is no signature to verify, and the connector does not pretend
otherwise. The trust anchor is the loopback bridge (it answers the GET
hub.challenge handshake with the verify token and forwards POSTs with an
x-yt-bridge header it only sets for channels whose handshake it verified)
plus the kernel ingest key. on_ingest refuses deliveries without
x-yt-bridge (custom.youtube.webhook.rejected), parses newVideoNotification
entries into canonical events (unknown payloads become type "unknown"
WITHOUT crashing) and can trigger REAL kernel tasks per event type.

Security posture: tokens live only in the Fernet-encrypted
`yt_accounts_json` secret (plus the fs-jail refresh cache) and are scrubbed
from every error, log and journal line; dolphin mode stores NO proxy
credentials (the bridge reads them from the Dolphin profile config at call
time); hosts are FIXED — www.googleapis.com for the Data API,
oauth2.googleapis.com for the token endpoint — a prompt-injected tree
cannot aim tokens anywhere else.

Plugin-to-plugin rule of the pack: no plugin imports another plugin.
Composition happens in trees; yt_accounts that ride Dolphin profiles use
the dolphin-connector plugin (namespace "youtube") and the bridge sidecar
shipped next to this file.
"""
import hashlib
import json
import sqlite3
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import closing

CTX = None

HOST_API = "www.googleapis.com"             # YouTube Data API v3 (fixed)
HOST_OAUTH = "oauth2.googleapis.com"        # Google OAuth 2.0 token endpoint
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8082"
DEFAULT_API_VERSION = "v3"
BRIDGE_START_CMD = ("cd plugins/youtube-connector/bridge && pip install -r "
                    "requirements-bridge.txt && python main.py serve "
                    "--host 127.0.0.1 --port 8082")
EVENTS_JOURNAL = "events.jsonl"
AUDIT_FILE = "audit.jsonl"
AUDIT_STAMP = "tarelgo:youtube-connector:v1"
STATE_DB = "state.db"
JOURNAL_LINE_CAP = 3000
AUDIT_LINE_CAP = 2000
DEDUPE_H = 1                                # identical-body window (hours)
DEFAULT_MAX_PER_HOUR = 60
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)            # exponential ladder, READS only
MAX_ACCOUNTS = 50
DEFAULT_DAILY_UNITS = 9500                  # local ledger default
OFFICIAL_DAILY_UNITS = 10000                # Google's published project ceiling
TOKEN_MARGIN_S = 300                        # refresh 5 min before expiry
ACCESS_TOKEN_TTL_S = 3600                   # Google access tokens live ~1 h
TITLE_MAX = 100                             # official video title limit
DESCRIPTION_MAX = 5000                      # official description limit
TAGS_TOTAL_MAX = 500                        # official aggregate tag chars limit
TAGS_COUNT_MAX = 30
SHORTS_TAG = "#Shorts"
PRIVACY_STATUSES = ("public", "unlisted", "private")
MODERATION_STATUSES = ("heldForReview", "published", "rejected")
QUOTA_COSTS = {                             # Google's published cost table
    "videos.insert": 1600,
    "thumbnails.set": 50,
    "search.list": 100,
    "commentThreads.insert": 50,
    "comments.insert": 50,
    "comments.setModerationStatus": 50,
}
QUOTA_COST_DEFAULT = 1                      # plain list/read calls
RATE_LOCK = threading.Lock()
ATOM_NS = "{http://www.w3.org/2005/Atom}"
YT_ATOM_NS = "{http://www.youtube.com/xml/schemas/2015}"
TOK_DDL = ("CREATE TABLE IF NOT EXISTS tokens( key TEXT PRIMARY KEY,"
           " token TEXT, expires REAL, refresh TEXT DEFAULT '')")
QUOTA_DDL = ("CREATE TABLE IF NOT EXISTS quota("
             " day TEXT PRIMARY KEY, units INTEGER DEFAULT 0)")
RATE_DDL = ("CREATE TABLE IF NOT EXISTS rate( key TEXT, bucket TEXT,"
            " count INTEGER DEFAULT 0, PRIMARY KEY(key, bucket))")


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


def _flag(val) -> bool:
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("1", "true", "yes")


def _bridge_url() -> str:
    base = _cfg("yt_bridge_url", DEFAULT_BRIDGE_URL).rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = "http://" + base
    return base


def _api_version() -> str:
    v = _cfg("yt_api_version", DEFAULT_API_VERSION)
    return v if v.startswith("v") else f"v{v}"


def _api_path(call: str) -> str:
    """youtube/<version>/<call> — the version comes from config, the host
    stays FIXED in the transports."""
    return f"youtube/{_api_version()}/{str(call).lstrip('/')}"


def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — tests patch this; production goes through
    ctx.http (host allowlist enforced by the kernel)."""
    return CTX.http(method, url, headers=headers or {}, body=body, timeout=30.0)


def _tokens() -> list[str]:
    """Every credential that must never appear in an output string."""
    out = []
    for acc in (_accounts()[1] or {}).values():
        for key in ("access_token", "refresh_token", "client_secret", "app_secret"):
            val = str((acc or {}).get(key) or "")
            if val:
                out.append(val)
    bridge = _secret("yt_bridge_token")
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


def _set_vars(run_ctx: dict, data: dict) -> None:
    """Write the {yt.*} output vars — replace semantics, one ns dict."""
    try:
        run_ctx.setdefault("vars", {})["yt"] = data
    except Exception:  # noqa: BLE001
        pass


def _refuse(code: str, account_key: str, msg: str) -> tuple[bool, str]:
    """Local fail-closed refusal: journal + structured event + message."""
    _journal("refused", account=account_key, code=code)
    _emit("custom.youtube.refused", {"code": code, "account": account_key})
    return False, msg


# -------------------------------------------------------------- accounts
def _accounts() -> tuple[str, dict]:
    """(error, pool) — the admin-edited yt_accounts_json secret:
    {key: {connection_mode, access_token, refresh_token, client_id,
           client_secret, channel_id, profile_id, app_secret}}."""
    raw = _secret("yt_accounts_json")
    if not raw:
        return ("BAD_CONFIG: no yt_accounts_json secret — fill the account pool "
                "on the Plugins page (see the plugin README for the JSON shape)", {})
    try:
        data = json.loads(raw)
    except ValueError:
        return ("BAD_CONFIG: yt_accounts_json is not valid JSON", {})
    if not isinstance(data, dict) or not data:
        return ("BAD_CONFIG: yt_accounts_json must be a non-empty object of "
                "account entries", {})
    pool = {}
    for key, val in list(data.items())[:MAX_ACCOUNTS]:
        if not isinstance(val, dict):
            continue
        acc = {"key": str(key)[:64],
               "connection_mode": str(val.get("connection_mode") or "direct").strip().lower(),
               "access_token": str(val.get("access_token") or "").strip(),
               "refresh_token": str(val.get("refresh_token") or "").strip(),
               "client_id": str(val.get("client_id") or "").strip(),
               "client_secret": str(val.get("client_secret") or "").strip(),
               "channel_id": str(val.get("channel_id") or "").strip(),
               "profile_id": str(val.get("profile_id") or "").strip(),
               "app_secret": str(val.get("app_secret") or "").strip()}
        if acc["connection_mode"] not in ("direct", "dolphin"):
            acc["connection_mode"] = "direct"
        pool[acc["key"]] = acc
    if not pool:
        return ("BAD_CONFIG: yt_accounts_json has no valid account entries", {})
    return "", pool


def _pick_account(params: dict, pool: dict) -> tuple[dict, str]:
    asked = str(params.get("account") or "").strip()
    if asked:
        if asked not in pool:
            return {}, (f"BAD_CONFIG: account '{asked[:40]}' is not in "
                        f"yt_accounts_json — known: {', '.join(list(pool)[:10])}")
        return pool[asked], ""
    first = next(iter(pool))
    return pool[first], ""


def _direct_limit_state(pool: dict) -> dict:
    """(count of direct accounts, limit, policy) — the built-in rule that
    keeps 'direct' for ONE trusted own channel and pushes pools to dolphin
    (same seam as the facebook/instagram connectors)."""
    count = sum(1 for a in pool.values() if a["connection_mode"] == "direct")
    limit = _int_cfg("yt_direct_accounts_limit", 1, 1, 1000)
    policy = _cfg("yt_direct_mode_policy", "refuse").strip().lower()
    if policy not in ("refuse", "warn"):
        policy = "refuse"
    return {"count": count, "limit": limit, "policy": policy,
            "over_limit": count > limit}


# ------------------------------------------------------- token refresh cache
def _open_db():
    path = CTX.data_path(STATE_DB)
    con = sqlite3.connect(path, timeout=15)
    try:
        con.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error:  # noqa: BLE001 — WAL is an optimization
        pass
    return closing(con)


def _cached_token(account_key: str) -> tuple[str, float]:
    """(token, expires_at) from the fs-jail refresh cache; '' when absent or
    within the refresh margin."""
    if CTX is None:
        return "", 0.0
    try:
        with _open_db() as con, con:
            con.execute(TOK_DDL)
            row = con.execute("SELECT token, expires FROM tokens WHERE key=?",
                              [f"yt:{account_key}"]).fetchone()
            if row and float(row[1] or 0) > time.time() + TOKEN_MARGIN_S:
                return str(row[0] or ""), float(row[1])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass
    return "", 0.0


def _cached_refresh(account_key: str) -> str:
    if CTX is None:
        return ""
    try:
        with _open_db() as con, con:
            con.execute(TOK_DDL)
            row = con.execute("SELECT refresh FROM tokens WHERE key=?",
                              [f"yt:{account_key}"]).fetchone()
            return str(row[0] or "") if row else ""
    except Exception:  # noqa: BLE001
        return ""


def _store_cached_token(account_key: str, token: str, ttl_s: float) -> None:
    if CTX is None or not token:
        return
    try:
        with _open_db() as con, con:
            con.execute(TOK_DDL)
            con.execute("INSERT INTO tokens(key, token, expires) VALUES(?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET token=excluded.token, "
                        "expires=excluded.expires",
                        [f"yt:{account_key}", token,
                         time.time() + max(60.0, float(ttl_s))])
    except Exception:  # noqa: BLE001 — cache is an optimization
        pass


def _cached_tokens() -> list[str]:
    """All cached tokens and refresh tokens, for scrubbing."""
    if CTX is None:
        return []
    try:
        with _open_db() as con, con:
            con.execute(TOK_DDL)
            rows = con.execute("SELECT token, refresh FROM tokens").fetchall() or []
            out = []
            for r in rows:
                out.extend([str(v) for v in r if v])
            return out
    except Exception:  # noqa: BLE001
        return []


def _expires_at_iso(account: dict) -> str:
    """The connector-guard marker value: UTC ISO 8601 of the cached token
    expiry, or the literal 'unknown'."""
    if CTX is None:
        return "unknown"
    try:
        with _open_db() as con, con:
            con.execute(TOK_DDL)
            row = con.execute("SELECT expires FROM tokens WHERE key=?",
                              [f"yt:{account_key}"]).fetchone()
            if row and float(row[0] or 0) > 0:
                return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(row[0])))
    except Exception:  # noqa: BLE001
        pass
    return "unknown"


# ---------------------------------------------------------------- refresh
def _refresh_token(account: dict, refresh_token: str) -> dict:
    """POST oauth2.googleapis.com/token grant_type=refresh_token. Returns
    {ok, access_token?, expires_in?, expires_at?, error?} — never raises."""
    if not account["client_id"] or not account["client_secret"]:
        return {"ok": False, "error": (
            "BAD_CONFIG: account "
            f"'{account['key']}' has no client_id/client_secret — Google's "
            "refresh grant needs both (OAuth client of type 'Web application' "
            "in the Google Cloud Console)")}
    if not refresh_token:
        return {"ok": False, "error": (
            "BAD_CONFIG: account "
            f"'{account['key']}' has no refresh_token — run the OAuth consent "
            "flow offline (access_type=offline) and paste the refresh_token "
            "into the pool entry")}
    form = {"client_id": account["client_id"],
            "client_secret": account["client_secret"],
            "refresh_token": refresh_token,
            "grant_type": "refresh_token"}
    resp = _http("POST", f"https://{HOST_OAUTH}/token",
                 headers={"Content-Type": "application/x-www-form-urlencoded"},
                 body=urllib.parse.urlencode(form))
    try:
        data = json.loads(resp.get("text") or "{}")
    except ValueError:
        data = {}
    if not resp.get("ok"):
        return {"ok": False, "error": _scrub(
            f"token refresh failed (HTTP {resp.get('status')}): {str(data)[:200]}")}
    token = str((data or {}).get("access_token") or "").strip()
    if not token:
        return {"ok": False, "error": _scrub(
            f"token refresh answered without an access_token: {str(data)[:200]}")}
    expires_in = int((data or {}).get("expires_in") or ACCESS_TOKEN_TTL_S)
    _store_cached_token(account["key"], token, max(60, expires_in - TOKEN_MARGIN_S))
    _journal("token_refreshed", account=account["key"],
             ttl_minutes=round(expires_in / 60, 1))
    _audit("token_refreshed", account=account["key"])
    return {"ok": True, "access_token": token, "expires_in": expires_in,
            "expires_at": _expires_at_iso(account)}


def _effective_token(account: dict) -> str:
    """The freshest access token: fs-jail cache -> one auto refresh from the
    refresh_token -> the static secret token (the API call will then report
    the real error and the one-retry ladder gets another chance)."""
    cached, _ = _cached_token(account["key"])
    if cached:
        return cached
    if account.get("refresh_token") or _cached_refresh(account["key"]):
        refreshed = _refresh_token(account, _cached_refresh(account["key"])
                                   or account["refresh_token"])
        if refreshed.get("ok"):
            return str(refreshed["access_token"])
        if CTX is not None:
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


def _audit(note: str, **fields) -> None:
    """One JSONL line for every state-changing op, stamped for grep."""
    if CTX is None:
        return
    try:
        path = CTX.data_path(AUDIT_FILE)
        line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "stamp": AUDIT_STAMP,
                "note": note}
        line.update(fields)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, ensure_ascii=False)[:AUDIT_LINE_CAP] + "\n")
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


# ------------------------------------------------------------- transports
class DirectTransport:
    """www.googleapis.com through ctx.http — fixed host, no surprises.
    Binary uploads are impossible here by design (VIDEO_UPLOAD_REQUIRES_
    BRIDGE / THUMBNAIL_REQUIRES_BRIDGE refusals live in the ops)."""

    kind = "direct"

    def __init__(self, account: dict):
        self.account = account

    def api_call(self, method: str, path: str, *, query=None,
                 json_body=None) -> dict:
        url = f"https://{HOST_API}/{str(path).lstrip('/')}"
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
    """www.googleapis.com THROUGH the account's Dolphin profile proxy and
    binary upload work — the loopback bridge sidecar does the proxied call,
    the resumable video upload and the thumbnail bytes. No proxy data is
    stored here: the bridge resolves it from the Anty profile at call time."""

    kind = "dolphin"

    def __init__(self, account: dict):
        self.account = account

    def _bridge_post(self, endpoint: str, payload: dict) -> dict:
        url = f"{_bridge_url()}{endpoint}"
        headers = {"Content-Type": "application/json"}
        token = _secret("yt_bridge_token")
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
            "profile_id": self.account.get("profile_id")})
        return _bridge_resp(resp)

    def upload_video(self, meta: dict) -> dict:
        """Resumable videos.insert — the bridge fetches video_url and streams
        the bytes to www.googleapis.com (profile proxy)."""
        resp = self._bridge_post("/upload", {
            "op": "video", "video_url": meta.get("video_url"),
            "title": meta.get("title"), "description": meta.get("description"),
            "tags": meta.get("tags"), "category_id": meta.get("category_id"),
            "privacy_status": meta.get("privacy_status"),
            "made_for_kids": meta.get("made_for_kids"),
            "access_token": _current_token(),
            "profile_id": self.account.get("profile_id")})
        return _bridge_resp(resp)

    def set_thumbnail(self, meta: dict) -> dict:
        """Binary thumbnails.set — the bridge fetches image_url and POSTs the
        raw bytes (official ceiling 2 MB)."""
        resp = self._bridge_post("/upload", {
            "op": "thumbnail", "video_id": meta.get("video_id"),
            "image_url": meta.get("image_url"),
            "access_token": _current_token(),
            "profile_id": self.account.get("profile_id")})
        return _bridge_resp(resp)


def _bridge_resp(resp: dict) -> dict:
    """Normalize a bridge answer into the parsed-call shape (shared by
    api_call / upload_video / set_thumbnail)."""
    if resp.get("error") and not resp.get("status"):
        return {"ok": False, "status": 0, "data": None, "text": "",
                "token_invalid": False,
                "error": ("DOLPHIN_UNAVAILABLE: the YouTube bridge sidecar is "
                          f"not reachable at {_bridge_url()} — start it on the "
                          f"Dolphin Anty host: {BRIDGE_START_CMD} (see the plugin README)")}
    try:
        data = json.loads(resp.get("text") or "{}")
    except ValueError:
        data = {}
    status = int(resp.get("status") or 0)
    if status == 401 or (isinstance(data, dict) and data.get("code") == "BRIDGE_AUTH"):
        return {"ok": False, "status": status, "data": None, "text": "",
                "token_invalid": False,
                "error": ("DOLPHIN_UNAVAILABLE: bridge rejected the X-Bridge-Token "
                          "(set the same token in the yt_bridge_token secret and "
                          "TARELGO_BRIDGE_TOKEN env of the bridge)")}
    return {"ok": bool(resp.get("ok")), "status": status, "data": data,
            "text": str(resp.get("text") or ""), "token_invalid": status == 401,
            "error": ""}


def _current_token() -> str:
    return globals().get("_ACTIVE_TOKEN", "")


def _connect(params: dict) -> tuple[dict, object, str]:
    """connect(): validate config, apply the direct-mode pool rule, select the
    transport by the account's connection_mode. Returns (account, transport,
    error)."""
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
            _emit("custom.youtube.refused",
                  {"code": "DIRECT_MODE_LIMIT", "account": account["key"]})
            return {}, None, (
                f"DIRECT_MODE_LIMIT: {state['count']} accounts run in direct mode "
                f"(limit {state['limit']}) — mass work without browser isolation "
                "gets channels flagged; switch the pool to connection_mode=dolphin "
                "(Dolphin Anty profiles) or raise yt_direct_accounts_limit deliberately")
        if (not account["access_token"] and not _cached_token(account["key"])[0]
                and not account["refresh_token"]
                and not _cached_refresh(account["key"])):
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has no "
                              "access_token and no refresh_token — run the OAuth "
                              "consent flow first (see the plugin README)")
        if state["over_limit"]:
            CTX.log("warn", f"direct-mode over limit ({state['count']}/"
                            f"{state['limit']}) on account '{account['key']}' — "
                            "policy=warn, proceeding")
        globals()["_ACTIVE_TOKEN"] = _effective_token(account)
        return account, DirectTransport(account), ""
    # dolphin mode
    if not account["profile_id"]:
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' is in dolphin "
                          "mode but has no profile_id — set the Dolphin Anty "
                          "profile id (see the dolphin-connector plugin, "
                          "dolphin_ensure_account_profile with namespace=youtube)")
    globals()["_ACTIVE_TOKEN"] = _effective_token(account)
    return account, DolphinTransport(account), ""


def _disconnect() -> None:
    """disconnect(): HTTP is stateless — just drop the cached token."""
    globals()["_ACTIVE_TOKEN"] = ""


# --------------------------------------------------- quota ledger (fs jail)
def _today_key() -> str:
    """Project-local day — the ledger resets at local midnight."""
    return time.strftime("%Y-%m-%d")


def _quota_state() -> dict:
    budget = _int_cfg("yt_daily_units", DEFAULT_DAILY_UNITS, 1, 1_000_000)
    spent = 0
    if CTX is None:
        return {"day": _today_key(), "spent": 0, "budget": budget}
    try:
        with _open_db() as con, con:
            con.execute(QUOTA_DDL)
            horizon = time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400))
            con.execute("DELETE FROM quota WHERE day < ?", [horizon])
            row = con.execute("SELECT units FROM quota WHERE day=?",
                              [_today_key()]).fetchone()
            spent = int(row[0]) if row else 0
    except Exception:  # noqa: BLE001 — a dead ledger must not brick reads
        pass
    return {"day": _today_key(), "spent": spent, "budget": budget}


def _quota_gate(account_key: str, cost: int, call_key: str) -> str:
    """Refuse BEFORE the call when the documented cost would cross the
    project-day budget. Returns the structured refusal or ''. Nothing is
    recorded here — a refused call never consumes its quota guess."""
    state = _quota_state()
    if state["spent"] + cost <= state["budget"]:
        return ""
    msg = (f"QUOTA_BUDGET_EXCEEDED: {call_key} costs {cost} quota units and the "
           f"project ledger is at {state['spent']}/{state['budget']} units for "
           f"{state['day']} (resets at local midnight) — raise yt_daily_units "
           "deliberately or wait for the reset; Google's own ceiling is "
           f"{OFFICIAL_DAILY_UNITS} units/project/day")
    _journal("quota_refused", account=account_key, call=call_key, cost=cost,
             spent=state["spent"], budget=state["budget"])
    _emit("custom.youtube.refused",
          {"code": "QUOTA_BUDGET_EXCEEDED", "call": call_key, "cost": cost})
    return msg


def _quota_settle(cost: int, call_key: str) -> None:
    """Record the documented cost ONCE, after the call actually reached Google
    (status != 0)."""
    with RATE_LOCK:
        if CTX is None:
            return
        try:
            with _open_db() as con, con:
                con.execute(QUOTA_DDL)
                con.execute("INSERT INTO quota(day, units) VALUES(?,?) ON "
                            "CONFLICT(day) DO UPDATE SET units=units+?",
                            [_today_key(), cost, cost])
        except Exception:  # noqa: BLE001
            return
    _journal("quota_recorded", call=call_key, units=cost)


# --------------------------------------------------- api call + retry ladder
def _parse_api(resp: dict) -> dict:
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "text": str(resp.get("text") or ""), "error": "",
           "rate_limited": False, "token_invalid": False,
           "quota_platform": False, "reason": ""}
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
    if isinstance(gerr, dict):
        errs = gerr.get("errors")
        first = errs[0] if isinstance(errs, list) and errs and isinstance(errs[0], dict) else {}
        reason = str(gerr.get("reason") or first.get("reason") or "")
        message = str(gerr.get("message") or first.get("message") or out["text"][:200])
    else:
        reason = ""
        message = str(gerr or out["text"][:200])
    out["reason"] = reason[:48]
    rl, msg_l = reason.lower(), message.lower()
    if out["status"] == 401 or "invalidcredentials" in rl or "autherror" in rl \
            or "invalid credentials" in msg_l:
        out["token_invalid"] = True
        out["error"] = _scrub(f"YouTube rejected the access token (HTTP "
                              f"{out['status']}, reason {reason or '?'}): {message}")
    elif out["status"] == 429 or "ratelimitexceeded" in rl:
        out["rate_limited"] = True
        out["error"] = _scrub(f"YouTube rate limit hit (HTTP {out['status']}, "
                              f"reason {reason or '?'}): {message}")
    elif "quotaexceeded" in rl or "dailylimitexceeded" in rl:
        out["quota_platform"] = True
        out["error"] = _scrub(
            "QUOTA_PLATFORM_EXCEEDED: Google refused the call (HTTP "
            f"{out['status']}, reason {reason}): {message} — the project's "
            f"official {OFFICIAL_DAILY_UNITS} units/day are spent (Google resets "
            "at midnight Pacific time); the local ledger yt_daily_units may sit "
            "below or above the real number")
    else:
        out["error"] = _scrub(f"YouTube API error (HTTP {out['status']}, reason "
                              f"{reason or '?'}): {message}")
    return out


def _api_call(transport, account: dict, method: str, path: str, call_key: str,
              *, query=None, json_body=None) -> dict:
    """execute(): one Data API call with the quota ledger and the automatic
    token-refresh ladder — an expired access token triggers ONE forced
    refresh + retry (the TZ-required auto-refresh). READS back off
    exponentially on rate limits; WRITES never auto-retry (a blind
    publish/comment retry would double-post)."""
    method = method.upper()
    cost = QUOTA_COSTS.get(call_key, QUOTA_COST_DEFAULT)
    gate = _quota_gate(account["key"], cost, call_key)
    if gate:
        return {"ok": False, "status": 0, "data": None, "text": "",
                "rate_limited": False, "token_invalid": False,
                "quota_platform": False, "reason": "local_quota_gate", "error": gate}
    attempt = 0
    refreshed = False
    while True:
        parsed = _parse_api(transport.api_call(method, path, query=query,
                                               json_body=json_body))
        # record the documented cost on the ACTUAL response — a request
        # rejected purely on auth (401) never reached quota processing, so
        # it settles nothing; the retried call settles once below
        if parsed["status"] and not parsed["token_invalid"]:
            _quota_settle(cost, call_key)
        if parsed["token_invalid"] and not refreshed:
            refreshed = True
            res = _refresh_token(account, _cached_refresh(account["key"])
                                 or account["refresh_token"])
            if res.get("ok"):
                globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
                continue
            parsed["error"] = ("TOKEN_REFRESH_FAILED: "
                               f"{_scrub(res.get('error', ''))} — the access token "
                               "is expired and the refresh token refused to mint "
                               "a new one; re-run the OAuth consent flow for this "
                               "account")
            return parsed
        if not parsed["rate_limited"]:
            return parsed
        attempt += 1
        if method != "GET" or attempt > len(BACKOFF_S):
            return parsed
        delay = BACKOFF_S[attempt - 1]
        CTX.log("warn", f"YouTube rate limit — GET {str(path)[:50]} retry "
                        f"{attempt}/{len(BACKOFF_S)} in {delay:.0f}s")
        time.sleep(delay)


def _bridge_upload_ladder(transport, account: dict, fn) -> dict:
    """One bridge binary call with the same ONE refresh+retry ladder as
    _api_call (a 401 upload never landed, so the retry cannot double-post)."""
    parsed = fn()
    if parsed.get("token_invalid"):
        res = _refresh_token(account, _cached_refresh(account["key"])
                             or account["refresh_token"])
        if res.get("ok"):
            globals()["_ACTIVE_TOKEN"] = str(res["access_token"])
            parsed = fn()
        else:
            parsed["error"] = ("TOKEN_REFRESH_FAILED: "
                               f"{_scrub(res.get('error', ''))} — re-run the OAuth "
                               "consent flow for this account")
    return parsed


# ------------------------------------------------------------- publish ops
def _clean_tags(params: dict) -> tuple[list[str], str]:
    tags = params.get("tags")
    if isinstance(tags, str):
        raw = tags.strip()
        if raw.startswith("["):
            try:
                tags = json.loads(raw)
            except ValueError:
                return [], ("BAD_CONFIG: tags looks like JSON but does not parse "
                            "— send a real list or a comma-separated string")
        else:
            tags = raw.split(",")
    tags = [str(t).strip().lstrip("#") for t in (tags or []) if str(t).strip()]
    tags = tags[:TAGS_COUNT_MAX]
    total = sum(len(t) for t in tags)
    if total > TAGS_TOTAL_MAX:
        return [], (f"BAD_CONFIG: tags total {total} chars — the YouTube aggregate "
                    f"tags limit is {TAGS_TOTAL_MAX}")
    return tags, ""


def _op_publish_video(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    title = str(params.get("title") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    video_url = str(params.get("video_url") or "").strip()
    if not video_url or not title:
        return False, ("BAD_CONFIG: video_url and title are required ({text} "
                       "carries the run draft into the title)")
    if len(title) > TITLE_MAX:
        return False, (f"BAD_CONFIG: title is {len(title)} chars — the YouTube "
                       f"title limit is {TITLE_MAX}")
    description = str(params.get("description") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if len(description) > DESCRIPTION_MAX:
        return False, (f"BAD_CONFIG: description is {len(description)} chars — the "
                       f"YouTube description limit is {DESCRIPTION_MAX}")
    tags, err = _clean_tags(params)
    if err:
        return False, err
    privacy = str(params.get("privacy_status") or "private").strip().lower()
    if privacy not in PRIVACY_STATUSES:
        return False, ("BAD_CONFIG: privacy_status must be one of public, unlisted, "
                       "private (default private — fail-closed)")
    made_for_kids = _flag(params.get("made_for_kids"))
    is_shorts = _flag(params.get("is_shorts"))
    if is_shorts and SHORTS_TAG.lower() not in description.lower():
        description = (description + ("\n\n" if description else "") + SHORTS_TAG).strip()
    if transport.kind == "direct":
        return _refuse("VIDEO_UPLOAD_REQUIRES_BRIDGE", account["key"], (
            "VIDEO_UPLOAD_REQUIRES_BRIDGE: video uploads are fetched and streamed "
            "by the bridge sidecar via a resumable upload (the kernel transport "
            f"carries text only). Start it: {BRIDGE_START_CMD} — then switch this "
            "account to connection_mode=dolphin with a profile_id"))
    gate = _quota_gate(account["key"], QUOTA_COSTS["videos.insert"], "videos.insert")
    if gate:
        return False, gate
    meta = {"video_url": video_url, "title": title, "description": description,
            "tags": tags, "category_id": str(params.get("category_id") or ""),
            "privacy_status": privacy, "made_for_kids": made_for_kids}
    parsed = _bridge_upload_ladder(transport, account,
                                   lambda: transport.upload_video(meta))
    if parsed["status"] and not parsed["token_invalid"]:
        _quota_settle(QUOTA_COSTS["videos.insert"], "videos.insert")
    if not parsed["ok"]:
        return False, parsed["error"] or _scrub(parsed["text"][:200])
    video_id = str((parsed.get("data") or {}).get("id") or "").strip()
    if not video_id:
        return False, _scrub(f"upload answered without a video id: {parsed['text'][:160]}")
    _set_vars(run_ctx, {"video": {"video_id": video_id, "title": title,
                                  "privacy_status": privacy,
                                  "made_for_kids": made_for_kids,
                                  "is_shorts_hint": is_shorts,
                                  "account": account["key"]}})
    _audit("publish_video", account=account["key"], video_id=video_id,
           privacy=privacy, made_for_kids=made_for_kids)
    _journal("published", account=account["key"], video_id=video_id[:64],
             privacy=privacy)
    _emit("custom.youtube.post", {"account": account["key"], "video_id": video_id,
                                  "kind": "video", "privacy_status": privacy})
    shorts_note = (" Shorts classification stays YouTube's own call (vertical video "
                   "up to 3 minutes) — #Shorts was appended to the description as a "
                   "hint." if is_shorts else "")
    return True, (f"video {video_id} published on account '{account['key']}' "
                  f"(privacy {privacy}){shorts_note}")


def _op_set_thumbnail(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    video_id = str(params.get("video_id") or "").strip()
    image_url = str(params.get("image_url") or "").strip()
    if not video_id or not image_url:
        return False, "BAD_CONFIG: video_id and image_url are required"
    if not image_url.startswith(("http://", "https://")):
        return False, "BAD_CONFIG: image_url must be an http(s) URL the bridge can fetch"
    if transport.kind == "direct":
        return _refuse("THUMBNAIL_REQUIRES_BRIDGE", account["key"], (
            "THUMBNAIL_REQUIRES_BRIDGE: thumbnails are binary uploads (official "
            "ceiling 2 MB) — the kernel transport carries text only. Start the "
            f"bridge sidecar: {BRIDGE_START_CMD} — then switch this account to "
            "connection_mode=dolphin with a profile_id"))
    gate = _quota_gate(account["key"], QUOTA_COSTS["thumbnails.set"], "thumbnails.set")
    if gate:
        return False, gate
    parsed = _bridge_upload_ladder(
        transport, account,
        lambda: transport.set_thumbnail({"video_id": video_id, "image_url": image_url}))
    if parsed["status"] and not parsed["token_invalid"]:
        _quota_settle(QUOTA_COSTS["thumbnails.set"], "thumbnails.set")
    if not parsed["ok"]:
        return False, parsed["error"] or _scrub(parsed["text"][:200])
    items = (parsed.get("data") or {}).get("items") or []
    url = ""
    if items and isinstance(items[0], dict):
        url = str((items[0].get("default") or {}).get("url") or "")
    _set_vars(run_ctx, {"thumbnail": {"video_id": video_id, "url": url,
                                      "account": account["key"]}})
    _audit("set_thumbnail", account=account["key"], video_id=video_id)
    _journal("thumbnail_set", account=account["key"], video_id=video_id[:64])
    return True, (f"thumbnail set for video {video_id[:40]}"
                  + (f" — {url}" if url else ""))


# ---------------------------------------------------------------- read ops
def _op_read_channel(params: dict, run_ctx: dict, account: dict,
                     transport) -> tuple[bool, str]:
    parsed = _api_call(transport, account, "GET", _api_path("channels"),
                       "channels.list",
                       query={"part": "snippet,statistics", "mine": "true"})
    if not parsed["ok"]:
        return False, parsed["error"]
    items = (parsed.get("data") or {}).get("items") or []
    if not items or not isinstance(items[0], dict):
        return False, ("channel not found — mine=true returned no items; the OAuth "
                       "user has no YouTube channel or the token lacks the "
                       "youtube.readonly scope")
    ch = items[0]
    snip, stats = ch.get("snippet") or {}, ch.get("statistics") or {}
    _set_vars(run_ctx, {"channel": {"channel_id": str(ch.get("id") or ""),
                                    "title": str(snip.get("title") or ""),
                                    "custom_url": str(snip.get("customUrl") or ""),
                                    "description": str(snip.get("description") or "")[:400],
                                    "published_at": str(snip.get("publishedAt") or ""),
                                    "country": str(snip.get("country") or ""),
                                    "statistics": stats}})
    return True, (f"channel {snip.get('title') or ch.get('id')}: "
                  f"{stats.get('subscriberCount', '?')} subscribers, "
                  f"{stats.get('videoCount', '?')} videos, "
                  f"{stats.get('viewCount', '?')} views")


def _op_read_videos(params: dict, run_ctx: dict, account: dict,
                    transport) -> tuple[bool, str]:
    try:
        limit = max(1, min(50, int(params.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    query = str(params.get("query") or "").strip()
    if query:
        q = {"part": "snippet", "q": query, "type": "video", "maxResults": limit}
        if account["channel_id"]:
            q["channelId"] = account["channel_id"]
        parsed = _api_call(transport, account, "GET", _api_path("search"),
                           "search.list", query=q)
        if not parsed["ok"]:
            return False, parsed["error"]
        rows = []
        for item in (parsed.get("data") or {}).get("items") or []:
            if not isinstance(item, dict):
                continue
            snip = item.get("snippet") or {}
            rows.append({"video_id": str((item.get("id") or {}).get("videoId") or ""),
                         "title": str(snip.get("title") or "")[:150],
                         "channel_id": str(snip.get("channelId") or ""),
                         "channel_title": str(snip.get("channelTitle") or ""),
                         "published": str(snip.get("publishedAt") or "")})
        _set_vars(run_ctx, {"videos": rows, "source": "search.list"})
        return True, (f"{len(rows)} search result(s) for '{query[:60]}' "
                      "(search.list — 100 quota units)")
    # uploads playlist: channels.list(mine=true) -> playlistItems.list
    ch = _api_call(transport, account, "GET", _api_path("channels"),
                   "channels.list", query={"part": "contentDetails", "mine": "true"})
    if not ch["ok"]:
        return False, ch["error"]
    items = (ch.get("data") or {}).get("items") or []
    uploads = ""
    if items and isinstance(items[0], dict):
        uploads = str((((items[0].get("contentDetails") or {}).get("relatedPlaylists")
                        or {}).get("uploads")) or "")
    if not uploads:
        return False, ("uploads playlist not found — the OAuth user has no YouTube "
                       "channel (mine=true returned no contentDetails)")
    pi = _api_call(transport, account, "GET", _api_path("playlistItems"),
                   "playlistItems.list",
                   query={"part": "snippet,contentDetails", "playlistId": uploads,
                          "maxResults": limit})
    if not pi["ok"]:
        return False, pi["error"]
    rows = []
    for item in (pi.get("data") or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        snip = item.get("snippet") or {}
        rows.append({"video_id": str((item.get("contentDetails") or {}).get("videoId") or ""),
                     "title": str(snip.get("title") or "")[:150],
                     "published": str(snip.get("publishedAt") or ""),
                     "channel_id": str(snip.get("videoOwnerChannelId")
                                       or snip.get("channelId") or "")})
    _set_vars(run_ctx, {"videos": rows, "source": uploads})
    last = str(rows[-1].get("title"))[:60] if rows else ""
    return True, (f"{len(rows)} video(s) from the uploads playlist"
                  + (f"; last: {last}" if last else ""))


def _thread_rows(data) -> list:
    rows = []
    for item in (data or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        snip = item.get("snippet") or {}
        top = snip.get("topLevelComment") or {}
        tsnip = top.get("snippet") or {}
        rows.append({"thread_id": str(item.get("id") or ""),
                     "comment_id": str(top.get("id") or ""),
                     "video_id": str(snip.get("videoId") or ""),
                     "author": str(tsnip.get("authorDisplayName") or ""),
                     "text": str(tsnip.get("textDisplay") or "")[:500],
                     "like_count": tsnip.get("likeCount"),
                     "reply_count": snip.get("totalReplyCount"),
                     "published": str(tsnip.get("publishedAt") or "")})
    return rows


def _op_read_comments(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    video_id = str(params.get("video_id") or "").strip()
    try:
        limit = max(1, min(100, int(params.get("limit") or 25)))
    except (TypeError, ValueError):
        limit = 25
    q = {"part": "snippet", "maxResults": limit, "textFormat": "plainText"}
    if video_id:
        q["videoId"] = video_id
    elif account["channel_id"]:
        q["allThreadsRelatedToChannelId"] = account["channel_id"]
    else:
        return False, ("BAD_CONFIG: video_id is required (or set channel_id on the "
                       "account entry to read the whole channel's comment threads)")
    parsed = _api_call(transport, account, "GET", _api_path("commentThreads"),
                       "commentThreads.list", query=q)
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = _thread_rows(parsed.get("data"))
    _set_vars(run_ctx, {"comments": rows})
    scope = (f"video {video_id[:40]}" if video_id
             else f"channel {account['channel_id'][:40]}")
    return True, f"{len(rows)} comment thread(s) on {scope}"


def _op_post_comment(params: dict, run_ctx: dict, account: dict,
                     transport) -> tuple[bool, str]:
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    video_id = str(params.get("video_id") or "").strip()
    channel_id = str(params.get("channel_id") or account["channel_id"]).strip()
    if not text:
        return False, "BAD_CONFIG: text is required ({text} carries the run draft)"
    if not video_id and not channel_id:
        return False, ("BAD_CONFIG: video_id or channel_id is required — "
                       "commentThreads.insert needs a target")
    if len(text) > 10000:
        return False, f"BAD_CONFIG: text is {len(text)} chars — the comment limit is 10000"
    body = {"snippet": {"textOriginal": text}}
    if video_id:
        body["snippet"]["videoId"] = video_id
    if channel_id:
        body["snippet"]["channelId"] = channel_id
    parsed = _api_call(transport, account, "POST", _api_path("commentThreads"),
                       "commentThreads.insert", query={"part": "snippet"}, json_body=body)
    if not parsed["ok"]:
        return False, parsed["error"]
    thread_id = str((parsed.get("data") or {}).get("id") or "")
    _set_vars(run_ctx, {"comment": {"thread_id": thread_id, "video_id": video_id,
                                    "channel_id": channel_id,
                                    "account": account["key"]}})
    _audit("post_comment", account=account["key"], thread_id=thread_id, video_id=video_id)
    _journal("comment_posted", account=account["key"], thread_id=thread_id[:64])
    return True, (f"comment posted on {video_id[:36] or channel_id[:36]}: "
                  f"thread {thread_id[:40]}")


def _op_reply_comment(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    comment_id = str(params.get("comment_id") or "").strip()
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not comment_id or not text:
        return False, ("BAD_CONFIG: comment_id and text are required ({text} "
                       "carries the run draft)")
    if len(text) > 10000:
        return False, f"BAD_CONFIG: text is {len(text)} chars — the comment limit is 10000"
    parsed = _api_call(transport, account, "POST", _api_path("comments"),
                       "comments.insert", query={"part": "snippet"},
                       json_body={"snippet": {"parentId": comment_id,
                                              "textOriginal": text}})
    if not parsed["ok"]:
        return False, parsed["error"]
    reply_id = str((parsed.get("data") or {}).get("id") or "")
    _set_vars(run_ctx, {"reply": {"comment_id": reply_id, "parent_id": comment_id,
                                  "account": account["key"]}})
    _audit("reply_comment", account=account["key"], comment_id=reply_id, parent=comment_id)
    _journal("comment_replied", account=account["key"], parent=comment_id[:64],
             reply_id=reply_id[:64])
    return True, f"reply posted to comment {comment_id[:40]}: {reply_id[:40]}"


def _op_set_moderation(params: dict, run_ctx: dict, account: dict,
                       transport) -> tuple[bool, str]:
    comment_id = str(params.get("comment_id") or "").strip()
    status = str(params.get("moderation_status") or "heldForReview").strip()
    if not comment_id:
        return False, "BAD_CONFIG: comment_id is required"
    if status not in MODERATION_STATUSES:
        return False, ("BAD_CONFIG: moderation_status must be one of heldForReview, "
                       "published, rejected")
    ban = _flag(params.get("ban_author"))
    q = {"id": comment_id, "moderationStatus": status}
    if ban:
        q["banAuthor"] = "true"
    parsed = _api_call(transport, account, "POST",
                       _api_path("comments.setModerationStatus"),
                       "comments.setModerationStatus", query=q)
    if not parsed["ok"]:
        return False, parsed["error"]
    _set_vars(run_ctx, {"moderation": {"comment_id": comment_id, "status": status,
                                       "ban_author": ban, "account": account["key"]}})
    _audit("set_moderation", account=account["key"], comment_id=comment_id,
           status=status, ban_author=ban)
    _journal("moderation_set", account=account["key"], comment_id=comment_id[:64],
             status=status, ban=ban)
    verb = {"heldForReview": "held for review", "published": "published",
            "rejected": "rejected"}[status]
    return True, (f"comment {comment_id[:40]} {verb}"
                  + (" (author banned)" if ban else ""))


def _op_metrics(params: dict, run_ctx: dict, account: dict,
                transport) -> tuple[bool, str]:
    ids_raw = params.get("video_ids") or params.get("video_id") or ""
    if isinstance(ids_raw, (list, tuple)):
        ids = [str(x).strip() for x in ids_raw if str(x).strip()]
    else:
        ids = [s.strip() for s in str(ids_raw).split(",") if s.strip()]
    ids = ids[:50]
    if not ids:
        return False, ("BAD_CONFIG: video_id (or video_ids, up to 50 comma-separated "
                       "ids) is required")
    parsed = _api_call(transport, account, "GET", _api_path("videos"), "videos.list",
                       query={"part": "statistics", "id": ",".join(ids)})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = []
    for item in (parsed.get("data") or {}).get("items") or []:
        if not isinstance(item, dict):
            continue
        rows.append({"video_id": str(item.get("id") or ""),
                     "statistics": item.get("statistics") or {}})
    _set_vars(run_ctx, {"metrics": rows})
    heads = "; ".join(f"{r['video_id'][:14]} views={r['statistics'].get('viewCount', '?')}"
                      for r in rows[:5])
    return True, f"{len(rows)} metric row(s): {heads}"


def _op_refresh_token(params: dict, run_ctx: dict, account: dict,
                      transport) -> tuple[bool, str]:
    """Forced refresh (works for direct AND dolphin accounts: the token endpoint
    is reached through ctx.http either way)."""
    res = _refresh_token(account, _cached_refresh(account["key"])
                         or account["refresh_token"])
    if not res.get("ok"):
        return False, res.get("error", "TOKEN_REFRESH_FAILED")
    expires_at = str(res.get("expires_at") or "unknown")
    _set_vars(run_ctx, {"token": {"account": account["key"], "expires_at": expires_at,
                                  "ttl_minutes": round(int(res.get("expires_in")
                                                       or ACCESS_TOKEN_TTL_S) / 60, 1)}})
    return True, (f"access token refreshed for account '{account['key']}' ~1 h TTL "
                  f"— token_expires_at={expires_at}")


# ----------------------------------------------------------------- webhook
def _agent_event_from_entry(entry, now: str) -> dict:
    ev = {"provider": "youtube", "type": "unknown",
          "video_id": (entry.findtext(f"{YT_ATOM_NS}videoId") or "")[:64],
          "channel_id": (entry.findtext(f"{YT_ATOM_NS}channelId") or "")[:64],
          "title": (entry.findtext(f"{ATOM_NS}title") or "")[:200],
          "link": "", "author": "",
          "published": (entry.findtext(f"{ATOM_NS}published") or "")[:32],
          "ts": now, "raw_excerpt": ""}
    for link in entry.findall(f"{ATOM_NS}link"):
        if str(link.get("rel") or "alternate") in ("alternate", "self"):
            ev["link"] = str(link.get("href") or "")[:300]
            break
    ev["author"] = (entry.findtext(f"{ATOM_NS}author/{ATOM_NS}name") or "")[:120]
    if ev["video_id"]:
        ev["type"] = "video.published"
    else:
        try:
            ev["raw_excerpt"] = ET.tostring(entry, encoding="unicode")[:400]
        except Exception:  # noqa: BLE001
            ev["raw_excerpt"] = ""
    return ev


def _atom_events(body: str) -> list[dict]:
    """Canonical AgentEvent list from one PubSubHubbub ATOM delivery.
    newVideoNotification entries -> video.published; anything else (other
    notification kinds, feeds the hub invents later) -> type 'unknown' with a
    raw excerpt — the parser NEVER raises, per the spec."""
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    unknown = {"provider": "youtube", "type": "unknown", "video_id": "",
               "channel_id": "", "title": "", "link": "", "author": "",
               "published": "", "ts": now, "raw_excerpt": body[:400]}
    try:
        root = ET.fromstring(body)
        entries = root.findall(f"{ATOM_NS}entry")
        if not entries:
            return [dict(unknown)]
        return [_agent_event_from_entry(e, now) for e in entries]
    except Exception:  # noqa: BLE001 — never crash on a delivery
        return [dict(unknown)]


def _rate_ok(max_per_hour: int) -> bool:
    bucket = time.strftime("%Y%m%d%H")
    with _open_db() as con, con:
        con.execute(RATE_DDL)
        row = con.execute("SELECT count FROM rate WHERE key=? AND bucket=?",
                          ["webhook", bucket]).fetchone()
        used = int(row[0]) if row else 0
        if used >= max_per_hour:
            return False
        con.execute("INSERT INTO rate(key, bucket, count) VALUES(?,?,1) ON "
                    "CONFLICT(key, bucket) DO UPDATE SET count=count+1",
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
    """yt_tasks_json secret: {event_type: {agent_id, task_name?, tree}} —
    per-event routing into REAL kernel tasks."""
    raw = _secret("yt_tasks_json")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _submit_for_event(ev: dict, payload_text: str) -> None:
    mapping = _tasks_map().get(ev["type"])
    if not isinstance(mapping, dict):
        mapping = _tasks_map().get("*")
    if not isinstance(mapping, dict) or not isinstance(mapping.get("tree"), dict):
        return
    agent_id = mapping.get("agent_id") or _cfg("yt_webhook_agent_id")
    try:
        agent_id = int(agent_id)
    except (TypeError, ValueError):
        return
    repl = {"{{event_json}}": payload_text[:8000], "{{event_type}}": ev["type"],
            "{{event_title}}": ev.get("title") or "", "{{event_text}}": ev.get("title") or "",
            "{{event_actor}}": ev.get("author") or "",
            "{{event_target}}": ev.get("video_id") or "",
            "{{video_id}}": ev.get("video_id") or "",
            "{{channel_id}}": ev.get("channel_id") or "",
            "{{account_id}}": ev.get("channel_id") or ""}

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
    name = str(mapping.get("task_name") or f"YT {ev['type']}")[:120]
    ok, detail = CTX.tasks_submit(agent_id, name, tree)
    _journal("task_trigger", event_type=ev["type"], ok=bool(ok), detail=str(detail)[:160])
    if not ok:
        CTX.log("warn", f"webhook task refused: {_scrub(detail)}")


def _max_per_hour() -> int:
    return _int_cfg("yt_webhook_max_per_hour", DEFAULT_MAX_PER_HOUR, 1, 10000)


def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4: one PubSubHubbub ATOM delivery. Fail-closed: no
    x-yt-bridge trust header -> refused (PubSubHubbub feeds are UNSIGNED —
    only the loopback bridge, which verified the subscription with the
    hub.verify_token, may mark deliveries). The GET hub.challenge handshake
    happens once on the bridge sidecar (the kernel door is POST-only)."""
    global CTX
    CTX = ctx
    body = str(event.get("raw_text") or "")
    headers = event.get("headers") or {}
    if not str(headers.get("x-yt-bridge") or "").strip():
        _emit("custom.youtube.webhook.rejected",
              {"ip": event.get("ip"),
               "reason": "missing x-yt-bridge header — PubSubHubbub deliveries are "
                         "unsigned ATOM and are accepted only through the verified "
                         "loopback bridge"})
        ctx.log("warn", "youtube webhook refused: no x-yt-bridge header (unsigned "
                        "ATOM from an unverified source)")
        raise ValueError("401 refused: PubSubHubbub deliveries are unsigned — set up "
                         "the bridge sidecar so the x-yt-bridge trust header is added "
                         "(see README)")
    if not _rate_ok(_max_per_hour()):
        _journal("rate_capped", ip=event.get("ip"))
        raise ValueError("webhook hourly cap reached — PubSubHubbub retries later")
    if _dedupe_seen(body):
        _journal("skipped_duplicate")
        return
    events = _atom_events(body)
    for ev in events:
        _journal("event", type=ev["type"], video_id=ev["video_id"],
                 channel_id=ev["channel_id"], title=ev["title"][:120])
    _emit("custom.youtube.event",
          {"count": len(events), "types": sorted({e["type"] for e in events})})
    for ev in events:
        _submit_for_event(ev, body)


# --------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    err, pool = _accounts()
    state = _direct_limit_state(pool) if pool else {}
    dolphin = sum(1 for a in pool.values() if a["connection_mode"] == "dolphin")
    ctx.log("info", "youtube-connector loaded — Data API "
                    f"{_api_version()}, {len(pool)} account(s)"
                    + (f" ({dolphin} dolphin)" if pool else "")
                    + ("; direct-mode limit "
                       f"{state.get('limit')}/{state.get('count')} (policy "
                       f"{state.get('policy')})" if pool else "")
                    + ("" if not err else f"; {err}"))


def on_unload(ctx) -> None:
    _disconnect()
    ctx.log("info", "youtube-connector unloaded — cached token dropped")


# ------------------------------------------------------------------- actions
def _run_op(op, params: dict, run_ctx: dict) -> tuple[bool, str]:
    account, transport, err = _connect(params)
    if err:
        return False, _scrub(err)
    try:
        return op(params, run_ctx, account, transport)
    finally:
        _disconnect()


def action_yt_publish_video(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_publish_video`: {account?, video_url, title,
    description?, tags?, category_id?, privacy_status?, made_for_kids?,
    is_shorts?} — the bridge fetches the bytes and streams them via a
    resumable videos.insert (direct mode refuses)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_publish_video, params, run_ctx)


def action_yt_set_thumbnail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_set_thumbnail`: {account?, video_id, image_url} —
    bridge-only binary upload (official ceiling 2 MB)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_set_thumbnail, params, run_ctx)


def action_yt_read_channel(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_read_channel`: {account?} -> {yt.channel}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_channel, params, run_ctx)


def action_yt_read_videos(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_read_videos`: {account?, query?, limit?} — the uploads
    playlist via playlistItems.list, or search.list (100 quota units) when
    query is set -> {yt.videos}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_videos, params, run_ctx)


def action_yt_read_comments(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_read_comments`: {video_id?, limit?, account?} -> {yt.comments}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_read_comments, params, run_ctx)


def action_yt_post_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_post_comment`: {text, video_id?|channel_id?, account?} ->
    {yt.comment}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_post_comment, params, run_ctx)


def action_yt_reply_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_reply_comment`: {comment_id, text, account?} -> {yt.reply}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_reply_comment, params, run_ctx)


def action_yt_set_moderation(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_set_moderation`: {comment_id,
    moderation_status=heldForReview|published|rejected, ban_author?, account?}
    -> {yt.moderation}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_set_moderation, params, run_ctx)


def action_yt_metrics(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_metrics`: {video_id | video_ids (max 50), account?} ->
    {yt.metrics}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_metrics, params, run_ctx)


def action_yt_refresh_token(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_refresh_token`: {account?} — forced refresh from the
    refresh_token; caches in the fs jail and reports token_expires_at."""
    if CTX is None:
        return False, "plugin context is not initialized"
    err, pool = _accounts()
    if err:
        return False, err
    account, err = _pick_account(params, pool)
    if err:
        return False, err
    return _op_refresh_token(params, run_ctx, account, None)


def action_yt_accounts(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_accounts`: pool status — flags only, no tokens."""
    if CTX is None:
        return False, "plugin context is not initialized"
    err, pool = _accounts()
    if err:
        return False, err
    state = _direct_limit_state(pool)
    quota = _quota_state()
    bridge_ok = None  # unknown until a dolphin account asks
    rows = []
    for acc in pool.values():
        row = {"account": acc["key"], "mode": acc["connection_mode"],
               "channel_id": acc["channel_id"],
               "access_token": bool(acc["access_token"]),
               "refresh_token": bool(acc["refresh_token"]),
               "client_id": bool(acc["client_id"]),
               "client_secret": bool(acc["client_secret"]),
               "profile_id": acc["profile_id"],
               "token_expires_at": _expires_at_iso(acc)}
        if acc["connection_mode"] == "dolphin":
            if bridge_ok is None:
                probe = _http("GET", f"{_bridge_url()}/health")
                bridge_ok = bool(probe.get("ok")) or bool(probe.get("status"))
            row["bridge"] = "up" if bridge_ok else "DOWN"
        rows.append(row)
    _set_vars(run_ctx, {"accounts": rows,
                        "direct": {k: state[k] for k in ("count", "limit", "policy",
                                                         "over_limit")},
                        "quota": quota})
    summary = (f"{len(rows)} account(s); direct {state['count']}/{state['limit']} "
               f"(policy {state['policy']}"
               + (", OVER LIMIT" if state["over_limit"] else "") + ")"
               + f"; quota {quota['spent']}/{quota['budget']} units for {quota['day']}")
    lines = [f"- {r['account']}: mode={r['mode']}, channel_id={r['channel_id'] or '-'}"
             + ("" if r["mode"] == "direct" else
                f", profile={r['profile_id'] or 'MISSING'}"
                + (f", bridge={r.get('bridge')}" if "bridge" in r else ""))
             + f", token={'yes' if r['access_token'] else 'NO'}"
             + f", refresh={'yes' if r['refresh_token'] else 'NO'}"
             + f", token_expires_at={r['token_expires_at']}"
             for r in rows]
    return True, summary + "\n" + "\n".join(lines)


def action_yt_events_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `yt_events_tail`: {n?} -> {yt.events}."""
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
    _set_vars(run_ctx, {"events": rows})
    lines = [f"{r.get('ts')} [{r.get('note')}] {r.get('type', '')}"
             f" {str(r.get('title', ''))[:60]}" for r in rows]
    return True, "\n".join(lines) or "no youtube webhook events yet"


CTX = None
