# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — x-publisher: content publishing via the X API v2
(Plugin API 1.2).

One documented call does the whole job: `POST /2/tweets` with an OAuth 2.0
user-context access token. The adapter adds what the platform genuinely
has — a 280-char guard, `{text}` draft substitution — and honestly
refuses what it does not (no titles on X: a `title` param becomes the
first line).

Security posture:

- the admin runs the ONE-TIME PKCE consent flow themselves (three curl
  commands, documented in the plugin README — no embedded web server, no
  ports) and pastes the `access_token` + `refresh_token` + client
  credentials into four Fernet-encrypted secrets; nothing here ever sees
  the account password;
- the API host is FIXED to api.x.com — a prompt-injected tree cannot aim
  the publisher (and therefore the tokens) anywhere else;
- access tokens live ~2 h and are refreshed in memory via the documented
  `/2/oauth2/token` refresh grant; refresh tokens ROTATE on every use,
  so the current one is kept in the fs jail (revocable at any moment from
  the developer portal) — after an AIA restart the jail token is used
  first, the pasted secret one is the fallback;
- every error is scrubbed of all four credentials before it reaches the
  event bell; paid-tier limits are reported as the refusal they are,
  never retried into oblivion.

`{text}` in the post is replaced by the run's draft (`llm_output`), the
same convention kernel publish actions use.
"""
import base64
import json
import threading
import time
import urllib.parse

import httpx

CTX = None

API_BASE = "https://api.x.com"
POST_URL = f"{API_BASE}/2/tweets"
TOKEN_URL = f"{API_BASE}/2/oauth2/token"
CHAR_LIMIT = 280
TOKEN_TTL_S = 6600          # access tokens live ~2 h; refresh earlier
CALL_TIMEOUT_S = 20

_session_lock = threading.Lock()
_sess = {"access": "", "refresh": "", "expires": 0.0}


def _secret(key: str) -> str:
    try:
        return (CTX.secret(key) or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret is a config error
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    for key in ("access_token", "refresh_token", "client_id", "client_secret"):
        val = _secret(key)
        if val:
            out = out.replace(val, "***")
    with _session_lock:
        if _sess["access"]:
            out = out.replace(_sess["access"], "***")
        if _sess["refresh"]:
            out = out.replace(_sess["refresh"], "***")
    return out[:400]


def _jail_read() -> str:
    """The rotated refresh token from a previous run, if any."""
    try:
        path = CTX.data_path("refresh.json")
        with open(path, "r", encoding="utf-8") as fh:
            data = json.loads(fh.read() or "{}")
        return str(data.get("refresh_token") or "").strip()
    except Exception:  # noqa: BLE001 — no jail, no file, no problem
        return ""


def _jail_write(refresh: str) -> None:
    try:
        path = CTX.data_path("refresh.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"refresh_token": refresh,
                                 "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}))
    except Exception:  # noqa: BLE001 — the jail token is an optimization
        pass


def _http(method: str, url: str, *, headers=None, body=None, form=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        if form is not None:
            return client.request(method, url, headers=headers,
                                  content=urllib.parse.urlencode(form))
        return client.request(method, url, headers=headers,
                              content=body.encode() if body else None)


def _basic_auth() -> str:
    cred = f"{_secret('client_id')}:{_secret('client_secret')}"
    return "Basic " + base64.b64encode(cred.encode()).decode()


def _refresh_token() -> str:
    """The CURRENT refresh token: the jail's rotated one wins, the pasted
    secret is the fallback (documented restart story)."""
    with _session_lock:
        if _sess["refresh"]:
            return _sess["refresh"]
    jail = _jail_read()
    if jail:
        return jail
    return _secret("refresh_token")


def _new_session() -> tuple[dict, str]:
    refresh = _refresh_token()
    if not refresh:
        # a pasted access_token still buys one short call window
        pasted = _secret("access_token")
        if pasted:
            with _session_lock:
                _sess.update(access=pasted, refresh="",
                                expires=time.time() + 300)
            return {"access": pasted}, ""
        return {}, ("no refresh_token: paste one in the secrets "
                    "(PKCE flow, see the plugin README)")
    resp = _http("POST", TOKEN_URL,
                 headers={"Authorization": _basic_auth(),
                          "Content-Type": "application/x-www-form-urlencoded"},
                 form={"grant_type": "refresh_token",
                       "refresh_token": refresh})
    if resp.status_code != 200:
        pasted = _secret("access_token")
        if pasted:
            with _session_lock:
                _sess.update(access=pasted, refresh="",
                                expires=time.time() + 300)
            return {"access": pasted}, ""
        return {}, _scrub(f"token refresh failed (HTTP {resp.status_code}): "
                          f"{resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return {}, "token refresh returned non-JSON"
    access = str(data.get("access_token") or "").strip()
    rotated = str(data.get("refresh_token") or "").strip()
    if not access:
        return {}, "token refresh response has no access_token"
    with _session_lock:
        _sess.update(access=access,
                        refresh=rotated or refresh,
                        expires=time.time() + TOKEN_TTL_S)
    if rotated and rotated != refresh:
        _jail_write(rotated)   # refresh tokens rotate — keep the current
    return {"access": access}, ""


def _session() -> tuple[dict, str]:
    with _session_lock:
        if _sess["access"] and time.time() < _sess["expires"]:
            return {"access": _sess["access"]}, ""
    return _new_session()


def _reset() -> None:
    with _session_lock:
        _sess.update(access="", refresh="", expires=0.0)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ready = bool(_secret("client_id") and _secret("client_secret")
                 and _refresh_token())
    ctx.log("info", "x-publisher loaded — X API v2 writes via OAuth 2.0 "
                    f"({API_BASE}, fixed host); "
                    + ("credentials present" if ready
                       else "not configured: paste client_id/client_secret/"
                            "refresh_token secrets"))


def on_unload(ctx) -> None:
    _reset()
    ctx.log("info", "x-publisher unloaded — cached tokens dropped")


# ------------------------------------------------------------- action
def action_x_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `x_post`: {text, title?} — one tweet via POST /2/tweets."""
    if CTX is None:
        return False, "plugin context is not initialized"
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not text:
        return False, "nothing to post: fill 'text' ({text} carries the draft)"
    title = str(params.get("title") or "").strip()
    if title:
        text = f"{title}\n\n{text}"       # X has no titles — first line
    if len(text) > CHAR_LIMIT:
        return False, (f"post too long for X: {len(text)} > {CHAR_LIMIT} "
                       "chars (standard 280 limit)")
    sess, err = _session()
    if not sess:
        return False, err
    resp = _http("POST", POST_URL,
                 headers={"Authorization": f"Bearer {sess['access']}",
                          "Content-Type": "application/json"},
                 body=json.dumps({"text": text}))
    if resp.status_code == 401:
        # the cached token died mid-flight: one clean refresh, one retry
        _reset()
        sess, err = _session()
        if not sess:
            return False, err
        resp = _http("POST", POST_URL,
                     headers={"Authorization": f"Bearer {sess['access']}",
                              "Content-Type": "application/json"},
                     body=json.dumps({"text": text}))
    if resp.status_code == 403:
        return False, _scrub("X API refused the write (403): the app's tier "
                             "lacks write access or hit its monthly post "
                             f"cap — {resp.text[:120]}")
    if resp.status_code == 429:
        return False, _scrub("X API rate limit hit (429) — the tier's cap "
                             f"is exhausted, retry later — {resp.text[:120]}")
    if resp.status_code != 201:
        return False, _scrub(f"tweets HTTP {resp.status_code}: "
                             f"{resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "tweets returned non-JSON"
    tweet_id = str((data.get("data") or {}).get("id") or "").strip()
    CTX.log("info", f"x_post -> tweet {tweet_id[:24]}")
    url = f"https://x.com/i/web/status/{tweet_id}" if tweet_id else ""
    return True, f"posted to X: {url}" if url else \
        _scrub(f"posted to X ({resp.text[:80]})")
