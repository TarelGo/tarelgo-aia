# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — hashnode-publisher: articles through the Hashnode
GraphQL API (Plugin API 1.2).

One documented mutation: `publishPost` against the fixed host
`gql.hashnode.com` with a Personal Access Token. Markdown is the native
body format; tags go by slug+name (Hashnode matches existing tags
server-side), the draft-first rule maps onto the mutation's
`draft: true` flag, canonical URLs pass through for SEO.

Security posture:

- the token lives in the `pat` secret (Fernet-encrypted at rest,
  decrypted only at call time), scrubbed from every error; PATs are
  revocable in Hashnode account settings;
- the host is HARD-CODED to gql.hashnode.com — a prompt-injected tree
  cannot aim the publisher, and therefore the token, at an attacker.

`{text}` in the markdown is replaced by the run's draft (`llm_output`),
the same convention kernel publish actions use.
"""
import re
import urllib.parse

import httpx

CTX = None

GQL_HOST = "https://gql.hashnode.com"
CALL_TIMEOUT_S = 25
BODY_CAP = 200000
TITLE_CAP = 200


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _pat() -> str:
    try:
        return (CTX.secret("pat") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    pat = _pat()
    if pat:
        out = out.replace(pat, "***")
    return out[:400]


def slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    return slug or "tag"


def _http(method: str, url: str, *, headers=None, json_body=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers, json=json_body)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "hashnode-publisher loaded — publishPost mutation at "
                    "gql.hashnode.com (publication "
                    f"{'set' if _cfg('publication_id') else 'not configured'})")


def on_unload(ctx) -> None:
    ctx.log("info", "hashnode-publisher unloaded")


# ------------------------------------------------------------- action
def action_hashnode_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `hashnode_post`:
    {title, body, publication_id?, status?, tags?, subtitle?,
     canonical_url?, image?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    pat = _pat()
    if not pat:
        return False, "pat secret is not set — add a Hashnode Personal Access Token"
    title = str(params.get("title") or "").strip()
    if not title:
        return False, "param 'title' is required"
    if len(title) > TITLE_CAP:
        return False, f"title too long: {len(title)} > {TITLE_CAP} chars"
    body_md = str(params.get("body") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not body_md:
        return False, "nothing to publish: fill 'body' ({text} carries the draft)"
    if len(body_md) > BODY_CAP:
        return False, f"article too large: body {len(body_md)} > {BODY_CAP} chars"
    publication = str(params.get("publication_id")
                      or _cfg("publication_id") or "").strip()
    if not publication:
        return False, ("no publication_id: fill it in the config (the blog to "
                       "publish into) or pass it per post")
    status = str(params.get("status") or _cfg("default_status", "draft")).strip().lower()
    if status not in ("draft", "publish"):
        return False, "status must be draft or publish"
    tags = [t.strip() for t in str(params.get("tags") or "").split(",") if t.strip()]
    input_data = {
        "publicationId": publication,
        "title": title,
        "content": {"markdown": body_md},
        "draft": status == "draft",
    }
    if tags:
        input_data["tags"] = [{"slug": slugify(t), "name": t} for t in tags[:10]]
    subtitle = str(params.get("subtitle") or "").strip()
    if subtitle:
        input_data["subtitle"] = subtitle[:200]
    canonical = str(params.get("canonical_url") or "").strip()
    if canonical:
        input_data["canonicalUrl"] = canonical
    image = str(params.get("image") or "").strip()
    if image:
        input_data["coverImage"] = {"url": image}
    headers = {"Authorization": pat, "Content-Type": "application/json"}
    query = ("mutation PublishPost($input: PublishPostInput!) { publishPost(input: $input) "
             "{ post { id title url publication { id } } } }")
    try:
        resp = _http("POST", GQL_HOST, headers=headers,
                     json_body={"query": query, "variables": {"input": input_data}})
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code == 429:
        return False, "hashnode rate limit hit (HTTP 429) — try again later"
    if resp.status_code != 200:
        return False, _scrub(f"hashnode HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "hashnode returned non-JSON"
    errs = (data.get("errors") or [])
    if errs:
        msg = "; ".join(str(e.get("message") or "?") for e in errs[:3])
        return False, _scrub(f"hashnode GraphQL: {msg}")
    post = ((data.get("data") or {}).get("publishPost") or {}).get("post") or {}
    url = post.get("url") or ""
    CTX.log("info", f"hashnode_post -> '{title[:40]}' ({status})")
    return True, (f"created {'draft' if status == 'draft' else 'published'} "
                  f"article: {url}" if url else
                  f"created article (id {str(post.get('id'))[:20]})")
