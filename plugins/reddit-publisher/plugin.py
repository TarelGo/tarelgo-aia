# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — reddit-publisher: submissions via the official Reddit
OAuth API (Plugin API 1.2).

Two documented calls do the whole job: `POST /api/v1/access_token`
(script-app password grant) and `POST /r/{sub}/submit` on the OAuth
host. The adapter keeps what the platform genuinely has — `self` posts
and `link` posts, a 300-char title guard, `{text}` draft substitution —
and returns the permalink the platform hands back.

Security posture:

- the credential set is a **script app**: client_id + client_secret +
  the account's username/password, all four in Fernet-encrypted secrets,
  decrypted only at call time, scrubbed from every error. Reddit's own
  guidance: use a dedicated account and the app password it deserves;
- the hosts are FIXED (www.reddit.com for the token door,
  oauth.reddit.com for the API) — a prompt-injected tree cannot aim the
  adapter anywhere else;
- the access token is cached in memory (~55 min of its 1 h life) and
  re-minted on a 401 — nothing is written to disk, the fs jail stays
  empty;
- the User-Agent follows Reddit's documented convention
  `platform:app:version (by /u/name)` — polite clients get polite
  rate limits.

`{text}` in the body is replaced by the run's draft (`llm_output`).
"""
import base64
import threading
import time
import urllib.parse

import httpx

CTX = None

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
API_BASE = "https://oauth.reddit.com"
TITLE_CAP = 300
TEXT_CAP = 40000            # Reddit's hard limit for selftext/comments
TOKEN_TTL_S = 3300          # tokens live 1 h; re-mint earlier
CALL_TIMEOUT_S = 20

_token_lock = threading.Lock()
_token = {"value": "", "expires": 0.0, "ua": ""}


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret is a config error
        return ""


def _user_agent() -> str:
    return (f"tarelgo-aia:reddit-publisher:v1.0 "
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
        _token.update(value=tok, expires=time.time() + TOKEN_TTL_S,
                      ua=_user_agent())
    return {"token": tok}, ""


def _token_for() -> tuple[dict, str]:
    with _token_lock:
        if _token["value"] and time.time() < _token["expires"]:
            return {"token": _token["value"]}, ""
    return _new_token()


def _reset() -> None:
    with _token_lock:
        _token.update(value="", expires=0.0, ua="")


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ready = bool(_secret("client_id") and _secret("client_secret")
                 and _secret("username") and _secret("password"))
    ctx.log("info", "reddit-publisher loaded — submissions via the official "
                    f"OAuth API ({API_BASE}, fixed hosts); "
                    + ("script-app credentials present" if ready
                       else "not configured: paste client_id/client_secret/"
                            "username/password secrets"))


def on_unload(ctx) -> None:
    _reset()
    ctx.log("info", "reddit-publisher unloaded — cached token dropped")


# ------------------------------------------------------------- action
def action_reddit_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `reddit_post`: {sub?, title, kind?, text?|url?} —
    one submission via POST /r/{sub}/submit."""
    if CTX is None:
        return False, "plugin context is not initialized"
    for key in ("client_id", "client_secret", "username", "password"):
        if not _secret(key):
            return False, f"{key} secret is not set — add it on the Plugins page"
    sub = (str(params.get("sub") or "").strip()
           or _cfg_default_sub()).strip()
    if not sub or not (sub.isascii() and sub.replace("_", "").isalnum()):
        return False, ("no valid subreddit: fill 'sub' (e.g. selfhosted) or "
                       "the default_sub config")
    kind = str(params.get("kind") or "self").strip().lower()
    if kind not in ("self", "link"):
        return False, f"kind must be 'self' or 'link' (got '{kind[:20]}')"
    title = str(params.get("title") or "").strip()
    if not title:
        return False, "param 'title' is required"
    if len(title) > TITLE_CAP:
        return False, f"title too long for Reddit: {len(title)} > {TITLE_CAP}"
    form = {"api_type": "json", "sr": sub, "kind": kind, "title": title}
    if kind == "self":
        text = str(params.get("text") or "").replace(
            "{text}", str(run_ctx.get("llm_output") or "")).strip()
        if not text:
            return False, "nothing to post: fill 'text' ({text} carries the draft)"
        if len(text) > TEXT_CAP:
            return False, (f"body too long for Reddit: {len(text)} > "
                           f"{TEXT_CAP} chars")
        form["text"] = text
    else:
        url = str(params.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return False, "kind=link needs a valid http(s) 'url'"
        form["url"] = url
    tok, err = _token_for()
    if not tok:
        return False, err
    headers = {"Authorization": f"Bearer {tok['token']}",
               "User-Agent": _user_agent()}
    resp = _http("POST", f"{API_BASE}/r/{urllib.parse.quote(sub)}/submit",
                 headers=headers, form=form)
    if resp.status_code == 401:
        # the cached token died mid-flight: one clean re-auth, one retry
        _reset()
        tok, err = _token_for()
        if not tok:
            return False, err
        headers["Authorization"] = f"Bearer {tok['token']}"
        resp = _http("POST", f"{API_BASE}/r/{urllib.parse.quote(sub)}/submit",
                     headers=headers, form=form)
    if resp.status_code == 429:
        return False, _scrub("Reddit rate limit hit (429) — slow down; "
                             "free accounts get a small number of posts per "
                             f"minute/hour — {resp.text[:120]}")
    if resp.status_code != 200:
        return False, _scrub(f"submit HTTP {resp.status_code}: "
                             f"{resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "submit returned non-JSON"
    errors = ((data.get("json") or {}).get("errors")) or []
    if errors:
        first = errors[0] if isinstance(errors, list) and errors else errors
        return False, _scrub(f"reddit refused the submission: {first}")
    payload = (data.get("json") or {}).get("data") or {}
    link = str(payload.get("url") or "").strip()
    obj_id = str(payload.get("id") or "").strip()
    if not link and obj_id.startswith("t3_"):
        link = f"https://www.reddit.com/comments/{obj_id[3:]}"
    CTX.log("info", f"reddit_post -> r/{sub[:24]} {link[:60]}")
    return True, (f"submitted to r/{sub}: {link}" if link else
                  _scrub(f"submitted to r/{sub} ({resp.text[:80]})"))


def _cfg_default_sub() -> str:
    try:
        return (CTX.config("default_sub") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001
        return ""
