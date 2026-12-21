# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — reddit-commenter: comments via the official Reddit
OAuth API (Plugin API 1.2).

The `social.comment` contract adapter for Reddit: one documented call,
`POST /api/comment` with a `thing_id` (`t3_...` = the post, `t1_...` =
another comment) and the body text. The auth machinery is the documented
script-app password grant, identical to `reddit-publisher` (the pack
rule is one self-contained module per folder): client credentials +
account password in Fernet secrets, token cached in memory ~55 min,
clean 401 re-mint, fixed hosts, polite documented User-Agent.

Everything is scrubbed from every error; rate-limit refusals surface as
the refusals they are — comments on free accounts are metered tightly
(Reddit's documented warm-up for new accounts applies).

`{text}` in the comment is replaced by the run's draft (`llm_output`).
"""
import base64
import threading
import time
import urllib.parse

import httpx

CTX = None

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API_BASE = "https://oauth.reddit.com"
TEXT_CAP = 40000            # Reddit's hard limit for comments
TOKEN_TTL_S = 3300          # tokens live 1 h; re-mint earlier
CALL_TIMEOUT_S = 20

_token_lock = threading.Lock()
_token = {"value": "", "expires": 0.0}


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret is a config error
        return ""


def _user_agent() -> str:
    return (f"tarelgo-aia:reddit-commenter:v1.0 "
            f"(by /u/{_secret('username') or 'unknown'})")


def _scrub(text: str) -> str:
    out = str(text)
    for key in ("client_id", "client_secret", "username", "password"):
        val = _secret(key)
        if val:
            out = out.replace(val, "***")
    with _token_lock:
        if _token["value"]:
            out = out.replace(_token["value"], "***")
    return out[:400]


def _http(method: str, url: str, *, headers=None, form=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers,
                              content=urllib.parse.urlencode(form or {}))


def _auth_basic() -> str:
    cred = f"{_secret('client_id')}:{_secret('client_secret')}"
    return "Basic " + base64.b64encode(cred.encode()).decode()


def _new_token() -> tuple[dict, str]:
    username, password = _secret("username"), _secret("password")
    if not username or not password:
        return {}, "username/password secrets are missing"
    resp = _http("POST", TOKEN_URL,
                 headers={"Authorization": _auth_basic(),
                          "User-Agent": _user_agent()},
                 form={"grant_type": "password", "username": username,
                       "password": password})
    if resp.status_code != 200:
        return {}, _scrub(f"token request failed (HTTP {resp.status_code}): "
                          f"{resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return {}, "token response is non-JSON"
    tok = str(data.get("access_token") or "").strip()
    if not tok:
        return {}, _scrub(f"token response has no access_token: "
                          f"{data.get('error') or 'unknown error'}")
    with _token_lock:
        _token.update(value=tok, expires=time.time() + TOKEN_TTL_S)
    return {"token": tok}, ""


def _token_for() -> tuple[dict, str]:
    with _token_lock:
        if _token["value"] and time.time() < _token["expires"]:
            return {"token": _token["value"]}, ""
    return _new_token()


def _reset() -> None:
    with _token_lock:
        _token.update(value="", expires=0.0)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ready = bool(_secret("client_id") and _secret("client_secret")
                 and _secret("username") and _secret("password"))
    ctx.log("info", "reddit-commenter loaded — comments via the official "
                    f"OAuth API ({API_BASE}, fixed hosts); "
                    + ("script-app credentials present" if ready
                       else "not configured: paste client_id/client_secret/"
                            "username/password secrets"))


def on_unload(ctx) -> None:
    _reset()
    ctx.log("info", "reddit-commenter unloaded — cached token dropped")


# ------------------------------------------------------------- action
def action_reddit_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reddit_comment`: {target_id, text} — one comment via
    POST /api/comment. target_id is a thing id: `t3_<id>` = a post,
    `t1_<id>` = another comment (a threaded reply)."""
    if CTX is None:
        return False, "plugin context is not initialized"
    for key in ("client_id", "client_secret", "username", "password"):
        if not _secret(key):
            return False, f"{key} secret is not set — add it on the Plugins page"
    target = str(params.get("target_id") or "").strip()
    if not (target.startswith("t3_") or target.startswith("t1_")) \
            or len(target) < 7:
        return False, ("param 'target_id' must be a thing id: t3_<base36> "
                       "for a post or t1_<base36> for a comment to reply to")
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not text:
        return False, "nothing to comment: fill 'text' ({text} carries the draft)"
    if len(text) > TEXT_CAP:
        return False, f"comment too long for Reddit: {len(text)} > {TEXT_CAP}"
    tok, err = _token_for()
    if not tok:
        return False, err
    form = {"api_type": "json", "thing_id": target, "text": text}
    headers = {"Authorization": f"Bearer {tok['token']}",
               "User-Agent": _user_agent()}
    resp = _http("POST", f"{API_BASE}/api/comment", headers=headers,
                 form=form)
    if resp.status_code == 401:
        # the cached token died mid-flight: one clean re-auth, one retry
        _reset()
        tok, err = _token_for()
        if not tok:
            return False, err
        headers["Authorization"] = f"Bearer {tok['token']}"
        resp = _http("POST", f"{API_BASE}/api/comment", headers=headers,
                     form=form)
    if resp.status_code == 429:
        return False, _scrub("Reddit rate limit hit (429) — new accounts "
                             "warm up slowly; slow down — "
                             f"{resp.text[:120]}")
    if resp.status_code != 200:
        return False, _scrub(f"comment HTTP {resp.status_code}: "
                             f"{resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "comment returned non-JSON"
    errors = ((data.get("json") or {}).get("errors")) or []
    if errors:
        first = errors[0] if isinstance(errors, list) and errors else errors
        return False, _scrub(f"reddit refused the comment: {first}")
    things = (((data.get("json") or {}).get("data")) or {}).get("things") or []
    comment = (things[0] or {}).get("data") or {} if things else {}
    c_id = str(comment.get("id") or "").strip()
    permalink = str(comment.get("permalink") or "").strip()
    link = f"https://www.reddit.com{permalink}" if permalink else ""
    CTX.log("info", f"reddit_comment -> {target[:16]} (id {c_id[:16]})")
    if link:
        return True, f"commented on Reddit: {link}"
    return True, _scrub(f"commented on Reddit (id {c_id or '?'}, "
                        f"parent {target[:24]})")
