# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — medium-publisher: articles through the Medium API
(Plugin API 1.2).

Two documented endpoints do the whole job: `GET /v1/me` (the author id,
fetched once per process and cached — it does not change) and
`POST /v1/users/{authorId}/posts` with a Bearer integration token. The
adapter enforces the platform's real caps honestly: 5 tags, a 100-char
title, draft-first by default; markdown and HTML are both native body
formats.

Security posture:

- the token lives in the `integration_token` secret (Fernet-encrypted
  at rest, decrypted only at call time), scrubbed from every error;
  Medium tokens are revocable in account settings;
- the host is HARD-CODED to api.medium.com — a prompt-injected tree
  cannot aim the publisher, and therefore the token, at an attacker.

`{text}` in the body is replaced by the run's draft (`llm_output`), the
same convention kernel publish actions use.
"""
import threading

import httpx

CTX = None

API_HOST = "https://api.medium.com"
TAGS_CAP = 5
TITLE_CAP = 100
BODY_CAP = 100000
CALL_TIMEOUT_S = 25

_author_lock = threading.Lock()
_author_id = ""


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _token() -> str:
    try:
        return (CTX.secret("integration_token") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    tok = _token()
    if tok:
        out = out.replace(tok, "***")
    return out[:400]


def _http(method: str, url: str, *, headers=None, json_body=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers, json=json_body)


def _author(headers: dict) -> tuple[str, str]:
    """The author id, cached for the process lifetime (it never changes)."""
    global _author_id
    with _author_lock:
        if _author_id:
            return _author_id, ""
    try:
        resp = _http("GET", f"{API_HOST}/v1/me", headers=headers)
    except Exception as exc:  # noqa: BLE001
        return "", f"{type(exc).__name__}: {exc}"
    if resp.status_code != 200:
        return "", f"/v1/me failed: HTTP {resp.status_code} (check the token)"
    try:
        aid = (resp.json().get("data") or {}).get("id") or ""
    except ValueError:
        return "", "/v1/me returned non-JSON"
    if not aid:
        return "", "/v1/me returned no author id"
    with _author_lock:
        _author_id = aid
    return aid, ""


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX, _author_id
    CTX = ctx
    with _author_lock:
        _author_id = ""          # a reload must not inherit a stale cache
    ctx.log("info", "medium-publisher loaded — /v1/me author id cached on "
                    "first post, articles via POST /v1/users/{id}/posts")


def on_unload(ctx) -> None:
    ctx.log("info", "medium-publisher unloaded")


# ------------------------------------------------------------- action
def action_medium_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `medium_post`:
    {title, body, content_format?, status?, tags?, canonical_url?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    token = _token()
    if not token:
        return False, ("integration_token secret is not set — add it on the "
                       "Plugins page")
    title = str(params.get("title") or "").strip()
    if not title:
        return False, "param 'title' is required"
    if len(title) > TITLE_CAP:
        return False, f"title too long for Medium: {len(title)} > {TITLE_CAP} chars"
    body = str(params.get("body") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not body:
        return False, "nothing to publish: fill 'body' ({text} carries the draft)"
    if len(body) > BODY_CAP:
        return False, f"article too large: body {len(body)} > {BODY_CAP} chars"
    fmt = str(params.get("content_format") or _cfg("content_format", "markdown"))
    if fmt not in ("markdown", "html"):
        return False, "content_format must be markdown or html"
    status = str(params.get("status") or _cfg("default_status", "draft")).strip().lower()
    if status not in ("draft", "public", "unlisted"):
        return False, "status must be draft, public or unlisted"
    headers = {"Authorization": f"Bearer {token}",
               "Content-Type": "application/json",
               "Accept": "application/json"}
    author, err = _author(headers)
    if not author:
        return False, err
    tags = [t.strip() for t in str(params.get("tags") or "").split(",") if t.strip()]
    if len(tags) > TAGS_CAP:
        tags = tags[:TAGS_CAP]
    payload = {"title": title, "contentFormat": fmt, "content": body,
               "publishStatus": status}
    if tags:
        payload["tags"] = tags
    canonical = str(params.get("canonical_url") or "").strip()
    if canonical:
        payload["canonicalUrl"] = canonical
    try:
        resp = _http("POST", f"{API_HOST}/v1/users/{author}/posts",
                     headers=headers, json_body=payload)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code in (401, 403):
        return False, "medium refused the token (HTTP 401/403) — rotate it"
    if resp.status_code == 429:
        return False, "medium rate limit hit (HTTP 429) — try again later"
    if resp.status_code not in (200, 201):
        return False, _scrub(f"medium HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "medium returned non-JSON"
    url = (data.get("data") or {}).get("url") or ""
    CTX.log("info", f"medium_post -> '{title[:40]}' ({status})")
    return True, (f"created {status} article: {url}" if url
                  else f"created {status} article")
