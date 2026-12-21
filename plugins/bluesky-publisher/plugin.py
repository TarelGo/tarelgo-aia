# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — bluesky-publisher: content publishing via the ATProtocol
(Plugin API 1.2).

Two documented XRPC calls do the whole job: `com.atproto.server.createSession`
(app password) and `com.atproto.repo.createRecord` with
`app.bsky.feed.post`. The adapter adds what the protocol genuinely has —
lang tags, reply threading (root+parent resolved with one extra
`com.atproto.repo.getRecord` call), a `via` label — and honestly refuses
what it does not (no titles on Bluesky: a `title` param becomes the
first line).

Security posture:

- the credential is an **app password** (revocable, scoped) living in
  the `app_password` secret — Fernet-encrypted at rest, decrypted only
  at call time, scrubbed from every error; the main account password
  never enters the config at all;
- the PDS host is fixed to bsky.social unless the admin lists a custom
  one in `allowed_hosts` — a prompt-injected tree cannot aim the
  publisher (and therefore the session token) at an attacker;
- sessions are cached in memory with a one-hour expiry and re-created
  on a 401 — no token is written to disk, the fs jail stays empty.

`{text}` in the post is replaced by the run's draft (`llm_output`), the
same convention kernel publish actions use.
"""
import threading
import time
import urllib.parse

import httpx

CTX = None

DEFAULT_PDS = "https://bsky.social"
DEFAULT_PDS_HOST = "bsky.social"
POST_LIMIT = 300           # Bluesky's 300-grapheme limit, approximated by chars
SESSION_TTL_S = 3600       # access JWTs live ~2h; refresh earlier
CALL_TIMEOUT_S = 20

_session_lock = threading.Lock()
_session = {"jwt": "", "did": "", "expires": 0.0, "pds": ""}


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _app_password() -> str:
    try:
        return (CTX.secret("app_password") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    pw = _app_password()
    if pw:
        out = out.replace(pw, "***")
    with _session_lock:
        if _session["jwt"]:
            out = out.replace(_session["jwt"], "***")
    return out[:400]


def host_allowed(host: str) -> bool:
    """Exact or `*.suffix` wildcard match against the admin allowlist."""
    host = (host or "").lower()
    if not host:
        return False
    for rule in _cfg("allowed_hosts").replace(";", ",").split(","):
        rule = rule.strip().lower()
        if not rule:
            continue
        if rule.startswith("*."):
            if host.endswith(rule[1:]):
                return True
        elif host == rule:
            return True
    return False


def _base() -> tuple[str, str]:
    raw = (_cfg("pds_url", DEFAULT_PDS) or DEFAULT_PDS).rstrip("/")
    try:
        parts = httpx.URL(raw)
    except Exception:  # noqa: BLE001
        return "", "pds_url is not a valid URL"
    host = (parts.host or "").lower()
    if parts.scheme != "https" or not host:
        return "", "pds_url must be an https URL"
    if host != DEFAULT_PDS_HOST and not host_allowed(host):
        return "", (f"PDS host '{host[:60]}' is not in allowed_hosts — "
                    "add it on the Plugins page")
    return str(parts), ""


def _http(method: str, url: str, *, headers=None, json_body=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers, json=json_body)


def _create_session(pds: str, handle: str, password: str) -> tuple[dict, str]:
    resp = _http("POST", f"{pds}/xrpc/com.atproto.server.createSession",
                 json_body={"identifier": handle, "password": password})
    if resp.status_code != 200:
        return {}, f"login failed (HTTP {resp.status_code}): {resp.text[:120]}"
    try:
        data = resp.json()
    except ValueError:
        return {}, "login returned non-JSON"
    jwt, did = data.get("accessJwt"), data.get("did")
    if not jwt or not did:
        return {}, "login response is missing accessJwt/did"
    with _session_lock:
        _session.update(jwt=jwt, did=did,
                        expires=time.time() + SESSION_TTL_S, pds=pds)
    return {"jwt": jwt, "did": did}, ""


def _session_for(pds: str) -> tuple[dict, str]:
    with _session_lock:
        fresh = (_session["jwt"] and _session["pds"] == pds
                 and time.time() < _session["expires"])
        cached = {"jwt": _session["jwt"], "did": _session["did"]} if fresh else None
    if cached:
        return cached, ""
    handle, password = _cfg("handle"), _app_password()
    if not handle or not password:
        return {}, "handle config or app_password secret is missing"
    return _create_session(pds, handle, password)


def _reset_session() -> None:
    with _session_lock:
        _session.update(jwt="", did="", expires=0.0, pds="")


def _resolve_reply(pds: str, jwt: str, reply_uri: str) -> tuple[dict, str]:
    """One documented lookup: com.atproto.repo.getRecord for the parent.
    Root = the parent's own root when it is itself a reply, else the
    parent."""
    if not reply_uri.startswith("at://") or reply_uri.count("/") < 3:
        return {}, ("reply_to must be an at-uri like "
                    "at://did:plc:.../app.bsky.feed.post/<rkey>")
    _, repo, collection, rkey = (reply_uri.split("/") + ["", "", ""])[:4]
    query = urllib.parse.urlencode({"repo": repo, "collection": collection,
                                    "rkey": rkey})
    try:
        resp = _http("GET", f"{pds}/xrpc/com.atproto.repo.getRecord?{query}",
                     headers={"Authorization": f"Bearer {jwt}"})
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return {}, f"reply parent lookup failed: {type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        return {}, f"reply parent lookup failed: HTTP {resp.status_code}"
    try:
        data = resp.json()
        cid = data.get("cid") or ""
        rec = data.get("value") or {}
    except ValueError:
        return {}, "reply parent lookup returned non-JSON"
    if not cid:
        return {}, "reply parent lookup returned no cid"
    parent = {"uri": reply_uri, "cid": cid}
    root = (rec.get("reply") or {}).get("root") or parent
    return {"root": root, "parent": parent}, ""


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    base, err = _base()
    ctx.log("info", "bluesky-publisher loaded — "
                    + (f"PDS {base}" if base else f"not configured: {err}"))


def on_unload(ctx) -> None:
    _reset_session()
    ctx.log("info", "bluesky-publisher unloaded — cached session dropped")


# ------------------------------------------------------------- action
def action_bluesky_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `bluesky_post`:
    {text, title?, language?, reply_to?, via?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    pds, err = _base()
    if not pds:
        return False, err
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not text:
        return False, "nothing to post: fill 'text' ({text} carries the draft)"
    title = str(params.get("title") or "").strip()
    if title:
        text = f"{title}\n\n{text}"       # Bluesky has no titles — first line
    if len(text) > POST_LIMIT:
        return False, (f"post too long: {len(text)} > {POST_LIMIT} chars "
                       "(Bluesky's 300-grapheme limit)")
    sess, err = _session_for(pds)
    if not sess:
        return False, err
    record = {
        "$type": "app.bsky.feed.post",
        "text": text,
        "createdAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    lang = str(params.get("language") or _cfg("default_language") or "").strip()
    if lang:
        record["langs"] = [lang]
    via = str(params.get("via") or "TarelGo AIA").strip()[:64]
    if via:
        record["via"] = via
    reply_to = str(params.get("reply_to") or "").strip()
    if reply_to:
        thread, err = _resolve_reply(pds, sess["jwt"], reply_to)
        if not thread:
            return False, err
        record["reply"] = thread
    body = {"repo": sess["did"], "collection": "app.bsky.feed.post",
            "record": record}
    headers = {"Authorization": f"Bearer {sess['jwt']}",
               "Content-Type": "application/json"}
    resp = _http("POST", f"{pds}/xrpc/com.atproto.repo.createRecord",
                 headers=headers, json_body=body)
    if resp.status_code == 401:
        # the cached token died mid-flight: one clean re-login, one retry
        _reset_session()
        sess, err = _session_for(pds)
        if not sess:
            return False, err
        headers["Authorization"] = f"Bearer {sess['jwt']}"
        resp = _http("POST", f"{pds}/xrpc/com.atproto.repo.createRecord",
                     headers=headers, json_body=body)
    if resp.status_code != 200:
        return False, _scrub(f"createRecord HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "createRecord returned non-JSON"
    uri = data.get("uri") or ""
    rkey = uri.rsplit("/", 1)[-1] if uri else ""
    handle = _cfg("handle") or "handle"
    public = f"https://bsky.app/profile/{handle}/post/{rkey}" if rkey else ""
    CTX.log("info", f"bluesky_post -> {uri[:48]}")
    return True, f"posted to Bluesky: {public}" if public else \
        f"posted to Bluesky ({uri[:60]})"
