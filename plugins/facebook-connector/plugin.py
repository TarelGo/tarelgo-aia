# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — facebook-connector: Facebook via Graph API with a
per-account transport switch (Plugin API 1.4).

Two connection modes, chosen PER ACCOUNT in the `fb_accounts_json`
secret — never globally (one trusted personal account may go direct,
while a pool rides isolated Dolphin Anty browser profiles):

    direct   — plain HTTPS to graph.facebook.com through ctx.http.
               Minimal overhead, no local components, no isolation:
               the built-in validation refuses (or warns, admin's
               explicit choice) once more than `direct_accounts_limit`
               accounts run in direct mode.
    dolphin  — the same Graph operations proxied through the local
               bridge sidecar (plugins/facebook-connector/bridge/):
               the bridge resolves the account's Dolphin Anty profile,
               performs the call THROUGH THAT PROFILE'S PROXY (the IP
               Facebook sees stays the profile's IP) and can drive the
               actual browser pages over CDP. If the bridge is not
               reachable the plugin returns a structured
               DOLPHIN_UNAVAILABLE error with a hint — it never fails
               silently.

Uniform contract: both transports implement the same
connect / execute / disconnect seam (`_connect()` validates and selects,
the operation functions execute, HTTP is stateless so disconnect is a
cache drop) — callers never learn which mode is in play.

Inbound (ingest door, API 1.4): Facebook webhook deliveries are verified
fail-closed against the account's app_secret (X-Hub-Signature-256 =
sha256=HMAC(body, app_secret); missing secret -> refused + audited, bad
signature -> refused + audited), parsed into the canonical AgentEvent
schema (unknown payloads become type "unknown" WITHOUT crashing) and
journalled; an optional per-event tree map triggers REAL kernel tasks.

Security posture:

  - tokens live only in the Fernet-encrypted `fb_accounts_json` secret
    and are scrubbed from every error, log and journal line;
  - dolphin mode stores NO proxy credentials: proxies belong to the
    Dolphin profile config (TZ requirement), the bridge reads them from
    the Anty API at call time;
  - rate limiting (Graph error codes 4/17/32/613) gets an exponential
    backoff on READS only — writes are refused loudly on the first hit,
    because a blind publish retry would double-post;
  - the Graph host is FIXED (graph.facebook.com / upload.facebook.com);
    a prompt-injected tree cannot aim tokens anywhere else.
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

GRAPH_HOST = "graph.facebook.com"
UPLOAD_HOST = "upload.facebook.com"          # allowlisted for future media
DEFAULT_VERSION = "v27.0"                    # current per Meta changelog
DEFAULT_BRIDGE_URL = "http://127.0.0.1:8078"

EVENTS_JOURNAL = "events.jsonl"
STATE_DB = "state.db"
JOURNAL_LINE_CAP = 3000
DEDUPE_H = 1                                 # identical-body window (hours)
DEFAULT_MAX_PER_HOUR = 60
BACKOFF_S = (1.0, 2.0, 4.0, 8.0)             # exponential ladder, READS only
RATE_ERROR_CODES = {4, 17, 32, 613}          # Graph API throttle codes
MAX_ACCOUNTS = 50

FEED_FIELDS = "id,message,created_time,permalink_url,from{id,name}"
COMMENT_FIELDS = "id,message,created_time,from{id,name}"
DEFAULT_METRICS = "post_impressions,post_clicks,post_reactions_like_total"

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


def _http(method: str, url: str, *, headers=None, body=None):
    """The single HTTP seam — tests patch this; production goes through
    ctx.http (host allowlist enforced by the kernel)."""
    return CTX.http(method, url, headers=headers or {}, body=body, timeout=15.0)


def _tokens() -> list[str]:
    """Every credential that must never appear in an output string."""
    out = []
    for acc in (_accounts()[1] or {}).values():
        for key in ("access_token", "app_secret"):
            val = str((acc or {}).get(key) or "")
            if val:
                out.append(val)
    bridge = _secret("fb_bridge_token")
    if bridge:
        out.append(bridge)
    return out


def _scrub(text: str) -> str:
    out = str(text)
    for tok in _tokens():
        out = out.replace(tok, "***")
    return out[:400]


# -------------------------------------------------------------- accounts
def _accounts() -> tuple[str, dict]:
    """(error, pool) — the admin-edited fb_accounts_json secret:
    {key: {connection_mode, access_token, page_id, app_secret, profile_id}}."""
    raw = _secret("fb_accounts_json")
    if not raw:
        return ("BAD_CONFIG: no fb_accounts_json secret — fill the account "
                "pool on the Plugins page (see the plugin README for the "
                "JSON shape)", {})
    try:
        data = json.loads(raw)
    except ValueError:
        return ("BAD_CONFIG: fb_accounts_json is not valid JSON", {})
    if not isinstance(data, dict) or not data:
        return ("BAD_CONFIG: fb_accounts_json must be a non-empty object "
                "of account entries", {})
    pool = {}
    for key, val in list(data.items())[:MAX_ACCOUNTS]:
        if not isinstance(val, dict):
            continue
        acc = {
            "key": str(key)[:64],
            "connection_mode":
                str(val.get("connection_mode") or "direct").strip().lower(),
            "access_token": str(val.get("access_token") or "").strip(),
            "page_id": str(val.get("page_id") or "").strip(),
            "app_secret": str(val.get("app_secret") or "").strip(),
            "profile_id": str(val.get("profile_id") or "").strip(),
        }
        if acc["connection_mode"] not in ("direct", "dolphin"):
            acc["connection_mode"] = "direct"
        pool[acc["key"]] = acc
    if not pool:
        return ("BAD_CONFIG: fb_accounts_json has no valid account entries",
                {})
    return "", pool


def _pick_account(params: dict, pool: dict) -> tuple[dict, str]:
    asked = str(params.get("account") or "").strip()
    if asked:
        if asked not in pool:
            return {}, (f"BAD_CONFIG: account '{asked[:40]}' is not in "
                        "fb_accounts_json — known: "
                        + ", ".join(list(pool)[:10]))
        return pool[asked], ""
    first = next(iter(pool))
    return pool[first], ""


# ---------------------------------------------- direct-mode pool validation
def _direct_limit_state(pool: dict) -> dict:
    """(count of direct accounts, limit, policy) — the built-in rule that
    keeps 'direct' for ONE trusted account and pushes pools to dolphin."""
    count = sum(1 for a in pool.values() if a["connection_mode"] == "direct")
    try:
        limit = max(1, int(_cfg("direct_accounts_limit", "1")))
    except ValueError:
        limit = 1
    policy = _cfg("direct_mode_policy", "refuse").strip().lower()
    if policy not in ("refuse", "warn"):
        policy = "refuse"
    return {"count": count, "limit": limit, "policy": policy,
            "over_limit": count > limit}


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
    """graph.facebook.com through ctx.http — fixed hosts, no surprises."""

    kind = "direct"

    def graph_call(self, method: str, path: str, *, query=None,
                   form=None, json_body=None) -> dict:
        url = f"https://{GRAPH_HOST}/{_version()}/{str(path).lstrip('/')}"
        params = dict(query or {})
        params.pop("access_token", None)      # token injected below, once
        if form is not None:
            form = dict(form)
            form.pop("access_token", None)
        if json_body is not None:
            # token rides the query string for JSON bodies (Graph accepts it)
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
    """graph.facebook.com THROUGH the account's Dolphin profile proxy —
    the loopback bridge sidecar does the proxied call (and can drive the
    browser over CDP). No proxy data is stored here: the bridge resolves
    it from the Anty profile at call time."""

    kind = "dolphin"

    def __init__(self, account: dict):
        self.account = account

    def _bridge_post(self, endpoint: str, payload: dict) -> dict:
        url = f"{_bridge_url()}{endpoint}"
        headers = {"Content-Type": "application/json"}
        token = _secret("fb_bridge_token")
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
            "profile_id": self.account.get("profile_id"),
        })
        if resp.get("error") and not resp.get("status"):
            return {"ok": False, "status": 0, "data": None,
                    "error": (
                        "DOLPHIN_UNAVAILABLE: the Facebook bridge sidecar "
                        f"is not reachable at {_bridge_url()} — start it on "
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
                             "fb_bridge_token secret and TARELGO_BRIDGE_TOKEN "
                             "env of the bridge)",
                    "text": ""}
        return {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
                "data": data, "text": str(resp.get("text") or ""),
                "error": ""}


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
            _emit("custom.facebook.refused",
                  {"code": "DIRECT_MODE_LIMIT", "account": account["key"]})
            return {}, None, msg
        if not account["access_token"]:
            return {}, None, (f"BAD_CONFIG: account '{account['key']}' has "
                              "no access_token — a page access token is "
                              "required for direct mode")
        if state["over_limit"]:
            CTX.log("warn", f"direct-mode over limit ({state['count']}/"
                            f"{state['limit']}) on account "
                            f"'{account['key']}' — policy=warn, proceeding")
        globals()["_ACTIVE_TOKEN"] = account["access_token"]
        return account, DirectTransport(), ""
    # dolphin mode
    if not account["profile_id"]:
        return {}, None, (f"BAD_CONFIG: account '{account['key']}' is in "
                          "dolphin mode but has no profile_id — set the "
                          "Dolphin Anty profile id (see the "
                          "dolphin-connector plugin, "
                          "dolphin_ensure_account_profile)")
    globals()["_ACTIVE_TOKEN"] = account["access_token"]
    return account, DolphinTransport(account), ""


def _disconnect() -> None:
    """disconnect(): HTTP is stateless — just drop the cached token."""
    globals()["_ACTIVE_TOKEN"] = ""


# --------------------------------------------------- graph call + backoff
def _parse_graph(resp: dict) -> dict:
    out = {"ok": bool(resp.get("ok")), "status": int(resp.get("status") or 0),
           "data": None, "text": str(resp.get("text") or ""), "error": "",
           "rate_limited": False}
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
    if out["status"] == 429 or code in RATE_ERROR_CODES:
        out["rate_limited"] = True
        out["error"] = _scrub("Graph API rate limit hit "
                              f"(code {code or '?'}, HTTP {out['status']}): "
                              f"{(gerr or {}).get('message') or text[:120]}")
    else:
        out["error"] = _scrub(f"Graph API error (HTTP {out['status']}): "
                              f"{(gerr or {}).get('message') or text[:200]}")
    return out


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


# ------------------------------------------------------------- operations
def _need_target(account: dict, params: dict) -> tuple[str, str]:
    target = str(params.get("target_id") or account.get("page_id") or "").strip()
    if not target:
        return "", ("BAD_CONFIG: no target — set page_id on the account or "
                    "pass target_id in the params")
    return target, ""


def _op_post(params: dict, run_ctx: dict, account: dict,
             transport) -> tuple[bool, str]:
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    image_url = str(params.get("image_url") or "").strip()
    link = str(params.get("link") or "").strip()
    if not text and not image_url:
        return False, ("nothing to publish: fill 'text' ({text} carries the "
                       "run draft) or 'image_url'")
    target, err = _need_target(account, params)
    if err:
        return False, err
    if image_url:
        form = {"url": image_url}
        if text:
            form["caption"] = text[:8000]
        parsed = _graph(transport, "POST", f"{target}/photos", form=form)
        object_word = "photo"
    else:
        form = {"message": text}
        if link:
            form["link"] = link
        parsed = _graph(transport, "POST", f"{target}/feed", form=form)
        object_word = "post"
    if not parsed["ok"]:
        return False, parsed["error"] or "Graph call failed"
    post_id = str((parsed.get("data") or {}).get("id") or "").strip()
    if not post_id:
        return False, _scrub(f"Graph answered without an id: "
                             f"{parsed['text'][:120]}")
    permalink = ""
    if not image_url:
        got = _graph(transport, "GET", str(post_id),
                     query={"fields": "permalink_url"})
        permalink = str((got.get("data") or {}).get("permalink_url") or "")
    try:
        run_ctx.setdefault("vars", {})["fb"] = {
            "post": {"id": post_id, "permalink": permalink,
                     "account": account["key"], "target": target}}
    except Exception:  # noqa: BLE001
        pass
    _journal("published", account=account["key"], target=target,
             kind=object_word, post_id=post_id[:64])
    _emit("custom.facebook.post", {"account": account["key"],
                                   "target": target, "post_id": post_id[:64],
                                   "kind": object_word})
    detail = f"{object_word} published to {target}: {post_id}"
    if permalink:
        detail += f" — {permalink}"
    return True, detail


def _op_feed(params: dict, run_ctx: dict, account: dict,
             transport) -> tuple[bool, str]:
    target, err = _need_target(account, params)
    if err:
        return False, err
    try:
        limit = max(1, min(50, int(params.get("limit") or 10)))
    except (TypeError, ValueError):
        limit = 10
    parsed = _graph(transport, "GET", f"{target}/feed",
                    query={"fields": FEED_FIELDS, "limit": limit})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = (parsed.get("data") or {}).get("data") or []
    if not isinstance(rows, list):
        rows = []
    try:
        run_ctx.setdefault("vars", {})["fb"] = {"feed": rows}
    except Exception:  # noqa: BLE001
        pass
    last = str((rows[-1] if rows else {}).get("message") or "")[:80]
    return True, f"{len(rows)} post(s) read from {target}" + (f"; last: {last}" if last else "")


def _op_comments(params: dict, run_ctx: dict, account: dict,
                 transport) -> tuple[bool, str]:
    post_id = str(params.get("post_id") or "").strip()
    if not post_id:
        return False, "BAD_CONFIG: post_id is required"
    try:
        limit = max(1, min(100, int(params.get("limit") or 25)))
    except (TypeError, ValueError):
        limit = 25
    parsed = _graph(transport, "GET", f"{post_id}/comments",
                    query={"fields": COMMENT_FIELDS, "limit": limit})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = (parsed.get("data") or {}).get("data") or []
    try:
        run_ctx.setdefault("vars", {})["fb"] = {"comments": rows}
    except Exception:  # noqa: BLE001
        pass
    return True, f"{len(rows)} comment(s) read from post {post_id[:40]}"


def _op_reply(params: dict, run_ctx: dict, account: dict,
              transport) -> tuple[bool, str]:
    comment_id = str(params.get("comment_id") or "").strip()
    message = str(params.get("message") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not comment_id or not message:
        return False, ("BAD_CONFIG: comment_id and message are required "
                       "({text} carries the run draft)")
    parsed = _graph(transport, "POST", f"{comment_id}/comments",
                    form={"message": message})
    if not parsed["ok"]:
        return False, parsed["error"]
    reply_id = str((parsed.get("data") or {}).get("id") or "")
    _journal("replied", account=account["key"], comment_id=comment_id[:64])
    return True, f"reply posted to comment {comment_id[:40]}: {reply_id[:40]}"


def _op_message(params: dict, run_ctx: dict, account: dict,
                transport) -> tuple[bool, str]:
    recipient = str(params.get("recipient_id") or "").strip()
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not recipient or not text:
        return False, "BAD_CONFIG: recipient_id and text are required"
    page_id, err = _need_target(account, params)
    if err:
        return False, err
    parsed = _graph(transport, "POST", f"{page_id}/messages",
                    json_body={"recipient": {"id": recipient},
                               "messaging_type": "RESPONSE",
                               "message": {"text": text[:2000]}})
    if not parsed["ok"]:
        return False, parsed["error"]
    mid = str(((parsed.get("data") or {}).get("message_id")) or "")
    return True, f"message sent from page {page_id[:30]} to {recipient[:30]}" \
                 + (f" (mid {mid[:30]})" if mid else "")


def _op_metrics(params: dict, run_ctx: dict, account: dict,
                transport) -> tuple[bool, str]:
    post_id = str(params.get("post_id") or "").strip()
    if not post_id:
        return False, "BAD_CONFIG: post_id is required"
    metrics = str(params.get("metrics") or DEFAULT_METRICS).strip()
    parsed = _graph(transport, "GET", f"{post_id}/insights",
                    query={"metric": metrics, "period": "lifetime"})
    if not parsed["ok"]:
        return False, parsed["error"]
    rows = (parsed.get("data") or {}).get("data") or []
    try:
        run_ctx.setdefault("vars", {})["fb"] = {"metrics": rows}
    except Exception:  # noqa: BLE001
        pass
    names = ", ".join(str((r or {}).get("name") or "") for r in rows[:6])
    return True, f"{len(rows)} metric(s) for {post_id[:40]}: {names}"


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
    """Canonical AgentEvent list from one webhook payload. Unknown shapes
    become type 'unknown' — the parser NEVER raises, per the spec."""
    events: list[dict] = []
    obj = str(payload.get("object") or "unknown")
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    for entry in payload.get("entry") or []:
        if not isinstance(entry, dict):
            continue
        entry_id = str(entry.get("id") or "")[:64]
        base = {"provider": "facebook", "object": obj,
                "account_id": account_id, "entry_id": entry_id,
                "field": "", "verb": "", "actor_id": "", "actor_name": "",
                "target_id": "", "text": "", "ts": now, "raw_excerpt": ""}
        changes = entry.get("changes") or []
        for change in changes:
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
            item = str(value.get("item") or "").lower()
            verb = str(value.get("verb") or "").lower()
            ev["verb"] = verb[:24]
            frm = value.get("from") if isinstance(value.get("from"), dict) else {}
            ev["actor_id"] = str(frm.get("id") or "")[:64]
            ev["actor_name"] = str(frm.get("name") or "")[:80]
            if ev["field"] == "feed" and item == "comment":
                ev["type"] = ("comment.created" if verb == "add"
                              else "comment.updated" if verb == "edited"
                              else "comment.removed")
                ev["text"] = str(value.get("message") or "")[:500]
                ev["target_id"] = str(value.get("post_id") or "")[:64]
                ev["comment_id"] = str(value.get("id") or "")[:64]
            elif ev["field"] == "feed" and item == "post":
                ev["type"] = "post.created" if verb == "add" else "post.removed"
                ev["text"] = str(value.get("message") or "")[:500]
                ev["target_id"] = str(value.get("id") or "")[:64]
            elif ev["field"] == "feed" and item == "reaction":
                ev["type"] = "reaction.added" if verb == "add" \
                    else "reaction.removed"
                ev["text"] = str(value.get("reaction_type") or "")[:40]
                ev["target_id"] = str(value.get("post_id") or "")[:64]
            elif ev["field"] == "feed" and item == "share":
                ev["type"] = "share.created"
                ev["target_id"] = str(value.get("post_id") or "")[:64]
            elif ev["field"] == "messages":
                # handled below via entry.messaging; keep the change row too
                ev["type"] = "unknown"
                ev["raw_excerpt"] = json.dumps(value, ensure_ascii=False)[:400]
            elif ev["field"] == "mentions":
                ev["type"] = "mention.created"
                ev["target_id"] = str(value.get("id") or "")[:64]
            else:
                ev["type"] = "unknown"
                ev["raw_excerpt"] = json.dumps(value, ensure_ascii=False)[:400]
            events.append(ev)
        for msg in entry.get("messaging") or []:
            if not isinstance(msg, dict):
                continue
            ev = dict(base)
            ev["field"] = "messages"
            m = msg.get("message") if isinstance(msg.get("message"), dict) \
                else {}
            sender = msg.get("sender") if isinstance(msg.get("sender"), dict) \
                else {}
            ev["actor_id"] = str(sender.get("id") or "")[:64]
            ev["text"] = str(m.get("text") or "")[:500]
            ev["message_id"] = str(m.get("mid") or "")[:64]
            ev["target_id"] = ev["actor_id"]
            if m.get("is_echo"):
                ev["type"] = "message.echo"
            elif m.get("text") or m.get("mid"):
                ev["type"] = "message.received"
            else:
                ev["type"] = "message.event"
            events.append(ev)
        if not changes and not entry.get("messaging"):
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
    """fb_tasks_json secret: {event_type: {agent_id, task_name?, tree}} —
    per-event routing into REAL kernel tasks."""
    raw = _secret("fb_tasks_json")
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
    name = str(mapping.get("task_name") or f"FB {ev['type']}")[:120]
    ok, detail = CTX.tasks_submit(agent_id, name, tree)
    _journal("task_trigger", event_type=ev["type"], ok=bool(ok),
             detail=str(detail)[:160])
    if not ok:
        CTX.log("warn", f"webhook task refused: {_scrub(detail)}")


def on_ingest(ctx, event: dict) -> None:
    """Plugin API 1.4: one Facebook webhook delivery. Fail-closed: no
    app_secret configured -> refused; bad/missing X-Hub-Signature-256 ->
    refused + audited. The GET hub.challenge handshake happens once on the
    bridge sidecar (the kernel door is POST-only) — see the README."""
    global CTX
    CTX = ctx
    body = str(event.get("raw_text") or "")
    sig = (event.get("headers") or {}).get("x-hub-signature-256", "")
    err, pool = _accounts()
    if err:
        _emit("custom.facebook.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "fb_accounts_json missing or invalid"})
        raise ValueError("401 refused: no app secrets configured")
    secrets = [a["app_secret"] for a in pool.values() if a["app_secret"]]
    if not secrets:
        _emit("custom.facebook.webhook.rejected_no_secret",
              {"ip": event.get("ip"),
               "reason": "no account has app_secret set"})
        raise ValueError("401 refused: no app_secret configured — "
                         "webhook verification is fail-closed")
    matched_account = ""
    if not any(_verify_sig(body, s, sig) for s in secrets):
        _emit("custom.facebook.webhook.rejected_bad_hmac",
              {"ip": event.get("ip"), "reason": "bad or missing signature"})
        ctx.log("warn", "facebook webhook refused: X-Hub-Signature-256 "
                        "mismatch")
        raise ValueError("401 refused: X-Hub-Signature-256 mismatch")
    try:
        payload = json.loads(body)
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    # match the entry id to an account page for attribution
    entry_ids = [str((e or {}).get("id") or "")
                 for e in (payload.get("entry") or [])
                 if isinstance(e, dict)]
    for acc in pool.values():
        if acc["page_id"] and acc["page_id"] in entry_ids:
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
    _emit("custom.facebook.event",
          {"count": len(events),
           "types": sorted({e["type"] for e in events}),
           "account": matched_account})
    for ev in events:
        _submit_for_event(ev, payload_json)


def _max_per_hour() -> int:
    try:
        return max(1, min(10000, int(_cfg("webhook_max_per_hour",
                                          str(DEFAULT_MAX_PER_HOUR)))))
    except ValueError:
        return DEFAULT_MAX_PER_HOUR


# --------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    err, pool = _accounts()
    state = _direct_limit_state(pool) if pool else {}
    ctx.log("info", "facebook-connector loaded — Graph API "
                    f"{_version()}, {len(pool)} account(s)"
                    + (f" ({sum(1 for a in pool.values() if a['connection_mode'] == 'dolphin')} "
                       "dolphin)" if pool else "")
                    + ("; direct-mode limit "
                       f"{state.get('limit')}/{state.get('count')} (policy "
                       f"{state.get('policy')})" if pool else "")
                    + ("" if not err else f"; {err}"))


def on_unload(ctx) -> None:
    _disconnect()
    ctx.log("info", "facebook-connector unloaded — cached token dropped")


# ------------------------------------------------------------------- actions
def _run_op(op, params: dict, run_ctx: dict) -> tuple[bool, str]:
    account, transport, err = _connect(params)
    if err:
        return False, _scrub(err)
    try:
        return op(params, run_ctx, account, transport)
    finally:
        _disconnect()


def action_fb_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `fb_post`: {account?, text, link?, image_url?,
    target_id?} — one post (feed) or photo (caption)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_post, params, run_ctx)


def action_fb_read_feed(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `fb_read_feed`: {account?, target_id?, limit?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_feed, params, run_ctx)


def action_fb_read_comments(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `fb_read_comments`: {account?, post_id, limit?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_comments, params, run_ctx)


def action_fb_reply(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `fb_reply`: {account?, comment_id, message}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_reply, params, run_ctx)


def action_fb_send_message(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `fb_send_message`: {account?, recipient_id, text}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_message, params, run_ctx)


def action_fb_metrics(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `fb_metrics`: {account?, post_id, metrics?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    return _run_op(_op_metrics, params, run_ctx)


def action_fb_accounts(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `fb_accounts`: pool status — flags only, no tokens."""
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
            "token": bool(acc["access_token"]),
            "page_id": acc["page_id"],
            "app_secret": bool(acc["app_secret"]),
            "profile_id": acc["profile_id"],
        }
        if acc["connection_mode"] == "dolphin":
            if bridge_ok is None:
                probe = _http("GET", f"{_bridge_url()}/health")
                bridge_ok = bool(probe.get("ok")) or bool(probe.get("status"))
            row["bridge"] = "up" if bridge_ok else "DOWN"
        rows.append(row)
    try:
        run_ctx.setdefault("vars", {})["fb"] = {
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
             + f", page_id={r['page_id'] or '-'}"
             for r in rows]
    return True, summary + "\n" + "\n".join(lines)


def action_fb_events_tail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `fb_events_tail`: {n?} -> {fb.events}."""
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
        run_ctx.setdefault("vars", {})["fb"] = {"events": rows}
    except Exception:  # noqa: BLE001
        pass
    lines = [f"{r.get('ts')} [{r.get('note')}] {r.get('type', '')}"
             f" {str(r.get('text', ''))[:60]}" for r in rows]
    return True, "\n".join(lines) or "no facebook webhook events yet"


CTX = None
