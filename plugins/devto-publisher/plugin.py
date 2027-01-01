# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — devto-publisher: articles through the Forem API
(Plugin API 1.2).

One documented endpoint: `POST https://dev.to/api/articles` with the
`api-key` header. Markdown is the native body format — the adapter
passes the draft through untouched, adds the SEO-relevant extras the
platform genuinely has (canonical URL, cover image, organization) and
enforces the platform's real caps: 4 tags, honest draft-first default.

Security posture:

- the key lives in the `api_key` secret (Fernet-encrypted at rest,
  decrypted only at call time), scrubbed from every error; dev.to keys
  are revocable in account settings and carry only the scopes the
  account grants;
- the host is HARD-CODED to dev.to — a prompt-injected tree cannot aim
  the publisher, and therefore the key, at an attacker host.

`{text}` in the body is replaced by the run's draft (`llm_output`), the
same convention kernel publish actions use.
"""
import httpx

CTX = None

API_HOST = "https://dev.to"
TAGS_CAP = 4
BODY_CAP = 200000
TITLE_CAP = 128           # dev.to rejects titles over 128
CALL_TIMEOUT_S = 25


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _key() -> str:
    try:
        return (CTX.secret("api_key") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    key = _key()
    if key:
        out = out.replace(key, "***")
    return out[:400]


def _http(method: str, url: str, *, headers=None, json_body=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers, json=json_body)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "devto-publisher loaded — articles via POST dev.to/api/articles")


def on_unload(ctx) -> None:
    ctx.log("info", "devto-publisher unloaded")


# ------------------------------------------------------------- action
def action_devto_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `devto_post`:
    {title, body, status?, tags?, canonical_url?, image?, description?,
     organization_id?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    key = _key()
    if not key:
        return False, "api_key secret is not set — add it on the Plugins page"
    title = str(params.get("title") or "").strip()
    if not title:
        return False, "param 'title' is required"
    if len(title) > TITLE_CAP:
        return False, f"title too long for dev.to: {len(title)} > {TITLE_CAP} chars"
    body_md = str(params.get("body") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not body_md:
        return False, "nothing to publish: fill 'body' ({text} carries the draft)"
    if len(body_md) > BODY_CAP:
        return False, f"article too large: body {len(body_md)} > {BODY_CAP} chars"
    status = str(params.get("status") or "").strip().lower()
    published = ({"publish": "true", "draft": "false"}.get(status)
                 or ("true" if str(params.get("published",
                     _cfg("default_published", "false"))).lower()
                     in ("1", "true", "yes", "on") else "false"))
    tags = [t.strip() for t in str(params.get("tags") or "").split(",") if t.strip()]
    if len(tags) > TAGS_CAP:
        tags = tags[:TAGS_CAP]
    article = {"title": title, "body_markdown": body_md, "published": published}
    if tags:
        article["tags"] = tags
    canonical = str(params.get("canonical_url") or "").strip()
    if canonical:
        article["canonical_url"] = canonical
    image = str(params.get("image") or "").strip()
    if image:
        article["main_image"] = image
    description = str(params.get("description") or "").strip()
    if description:
        article["description"] = description[:140]
    org = str(params.get("organization_id") or _cfg("organization_id") or "").strip()
    if org:
        article["organization_id"] = org
    headers = {"api-key": key, "Content-Type": "application/json"}
    try:
        resp = _http("POST", f"{API_HOST}/api/articles", headers=headers,
                     json_body={"article": article})
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code == 429:
        return False, "dev.to rate limit hit (HTTP 429) — try again later"
    if resp.status_code not in (200, 201):
        return False, _scrub(f"dev.to HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "dev.to returned non-JSON"
    url = data.get("url") or ""
    state = data.get("published") or published
    CTX.log("info", f"devto_post -> '{title[:40]}' (published {state})")
    return True, (f"created {'published' if state in (True, 'true') else 'draft'} "
                  f"article: {url}" if url else
                  f"created article (published {state})")
