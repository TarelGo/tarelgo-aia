# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — ghost-publisher: posts through the Ghost Admin API
(Plugin API 1.2).

One documented endpoint: `POST /ghost/api/admin/posts/` authenticated
by a short-lived HS256 JWT minted from the staff **Admin API key**
(`id:secret`). The JWT is built with Python stdlib only — hmac,
hashlib, base64 — no new dependencies, no OpenSSL calls: the kid goes
into the JWT header, the audience pins the API version
(`/v5/admin/`), the token lives five minutes, so a leaked journal line
never carries a long-lived credential.

Security posture:

- the admin API key lives in the `admin_api_key` secret (Fernet-
  encrypted at rest, decrypted only at call time), scrubbed from every
  error — and the key itself is revocable in Ghost's staff settings;
- the site is admin-configured and DOUBLY guarded: `admin_url` must be
  set AND its host must appear in `allowed_hosts`; plain HTTP is
  refused everywhere except loopback;
- draft-first by default; tags are resolved by NAME (Ghost accepts
  `{name}` tags and creates-or-matches them natively — no lookup call
  needed, the API does it).

`{text}` in the content is replaced by the run's draft (`llm_output`),
the same convention kernel publish actions use. Ghost stores HTML
(`html` field); generate the draft as HTML or wrap the markdown draft
at the source.
"""
import base64
import hashlib
import hmac
import json
import time

import httpx

CTX = None

CALL_TIMEOUT_S = 25
CONTENT_CAP = 60000
JWT_TTL_S = 300


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _admin_key() -> str:
    try:
        return (CTX.secret("admin_api_key") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    key = _admin_key()
    if key:
        out = out.replace(key, "***")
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
    raw = _cfg("admin_url")
    if not raw:
        return "", "admin_url is not set — fill it on the Plugins page"
    try:
        parts = httpx.URL(raw)
    except Exception:  # noqa: BLE001
        return "", "admin_url is not a valid URL"
    host = (parts.host or "").lower()
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        pass  # loopback dev instance
    else:
        return "", "admin_url must be https (plain http only for loopback)"
    if not host_allowed(host):
        return "", (f"admin host '{host[:60]}' is not in allowed_hosts — "
                    "add it on the Plugins page")
    return str(parts).rstrip("/"), ""


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def mint_jwt(key: str, api_version: str, now: float | None = None) -> str:
    """The stdlib HS256 Admin API JWT: {kid}.{claims}.{sig}. Five-minute
    TTL; the audience pins the API version, exactly as Ghost documents.
    Separated as a pure function so tests can assert its structure."""
    kid, _, secret = str(key or "").partition(":")
    if not kid or not secret:
        return ""
    now = int(now if now is not None else time.time())
    header = {"alg": "HS256", "typ": "JWT", "kid": kid}
    claims = {"iat": now, "exp": now + JWT_TTL_S,
              "aud": f"/{api_version}/admin/"}
    signing_input = (f"{_b64url(json.dumps(header, separators=(',', ':')).encode())}"
                     f".{_b64url(json.dumps(claims, separators=(',', ':')).encode())}")
    sig = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url(sig)}"


def _http(method: str, url: str, *, headers=None, json_body=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers, json=json_body)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    base, err = _base()
    ctx.log("info", "ghost-publisher loaded — " +
                    (f"site {base}" if base else f"not configured: {err}"))


def on_unload(ctx) -> None:
    ctx.log("info", "ghost-publisher unloaded")


# ------------------------------------------------------------- action
def action_ghost_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `ghost_post`:
    {title, content, status?, slug?, excerpt?, tags?, image?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    key = _admin_key()
    if not key or ":" not in key:
        return False, ("admin_api_key secret is not set (format 'id:secret' from "
                       "Ghost's staff settings) — fill it on the Plugins page")
    base, err = _base()
    if not base:
        return False, err
    title = str(params.get("title") or "").strip()
    if not title:
        return False, "param 'title' is required"
    content = str(params.get("content") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not content:
        return False, "nothing to publish: fill 'content' ({text} carries the draft)"
    if len(content) > CONTENT_CAP:
        return False, f"post too large: content {len(content)} > {CONTENT_CAP} chars"
    status = str(params.get("status") or _cfg("default_status", "draft")).strip().lower()
    if status not in ("draft", "published", "scheduled"):
        return False, "status must be draft, published or scheduled"
    post = {"title": title[:255], "html": content, "status": status}
    slug = str(params.get("slug") or "").strip()
    if slug:
        post["slug"] = slug[:190]
    excerpt = str(params.get("excerpt") or "").strip()
    if excerpt:
        post["excerpt"] = excerpt[:300]
    image = str(params.get("image") or "").strip()
    if image:
        post["feature_image"] = image
    tags = [t.strip() for t in str(params.get("tags") or "").split(",") if t.strip()]
    if tags:
        post["tags"] = [{"name": t} for t in tags[:10]]
    api_version = _cfg("api_version", "v5")
    jwt = mint_jwt(key, api_version)
    if not jwt:
        return False, "admin_api_key is malformed — expected 'id:secret'"
    headers = {"Authorization": f"Ghost {jwt}",
               "Content-Type": "application/json",
               "Accept-Version": api_version}
    try:
        resp = _http("POST", f"{base}/ghost/api/admin/posts/",
                     headers=headers, json_body={"posts": [post]})
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code not in (200, 201):
        return False, _scrub(f"ghost HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "ghost returned non-JSON"
    row = (data.get("posts") or [{}])[0]
    link = row.get("url") or ""
    post_id = row.get("id") or "?"
    CTX.log("info", f"ghost_post -> post {str(post_id)[:20]} ({status})")
    return True, (f"created {status} post: {link}" if link
                  else f"created {status} post (id {str(post_id)[:20]})")
