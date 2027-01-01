# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — wordpress-publisher: posts through the WordPress REST
API with Application Passwords (Plugin API 1.2).

One documented endpoint: `POST /wp-json/wp/v2/posts` (or any REST
post type) with HTTP Basic auth over an **Application Password** — no
OAuth dance, revocable in one click, scoped to write. The adapter adds
what the API genuinely has: draft-first statuses, slug, excerpt, and
category/tag resolution by NAME (a tree should not have to know that
"AI News" is id 42 — the adapter asks the site once per name).

Security posture:

- credentials live in the `app_user` / `app_password` secrets
  (Fernet-encrypted at rest, decrypted only at call time), scrubbed
  from every error; an Application Password can write posts and nothing
  else, and the admin account password never enters the config;
- the site is admin-configured, so the target is DOUBLY guarded:
  `site_url` must be set AND its host must appear in `allowed_hosts`
  — plain HTTP is refused everywhere except loopback (a dev site);
- responses are size-capped before they enter the run journal.

`{text}` in the content is replaced by the run's draft (`llm_output`),
the same convention kernel publish actions use. `content` is HTML —
WordPress stores HTML natively; generate the draft as HTML or wrap the
markdown draft at the source.
"""
import base64
import urllib.parse

import httpx

CTX = None

CALL_TIMEOUT_S = 25
CONTENT_CAP = 60000
TITLE_CAP = 250


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _creds() -> tuple[str, str]:
    try:
        user = (CTX.secret("app_user") or "").strip() if CTX else ""
        pw = (CTX.secret("app_password") or "").strip() if CTX else ""
        return user, pw
    except Exception:  # noqa: BLE001
        return "", ""


def _scrub(text: str) -> str:
    out = str(text)
    user, pw = _creds()
    if pw:
        out = out.replace(pw, "***")
    if user:
        out = out.replace(user, "***")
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
    raw = _cfg("site_url")
    if not raw:
        return "", "site_url is not set — fill it on the Plugins page"
    try:
        parts = httpx.URL(raw)
    except Exception:  # noqa: BLE001
        return "", "site_url is not a valid URL"
    host = (parts.host or "").lower()
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        pass  # loopback dev site
    else:
        return "", "site_url must be https (plain http only for loopback)"
    if not host_allowed(host):
        return "", (f"site host '{host[:60]}' is not in allowed_hosts — "
                    "add it on the Plugins page")
    return str(parts).rstrip("/"), ""


def _auth_header() -> str:
    user, pw = _creds()
    raw = base64.b64encode(f"{user}:{pw}".encode()).decode()
    return f"Basic {raw}"


def _http(method: str, url: str, *, headers=None, json_body=None,
          timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers, json=json_body)


def _resolve_terms(base: str, headers: dict, kind: str,
                   names: str) -> tuple[list[int], str]:
    """'ai news, releases' -> [42, 43] via the taxonomy search endpoint.
    A name the site does not know is skipped loudly in the note."""
    ids, unknown = [], []
    for name in [n.strip() for n in names.split(",") if n.strip()]:
        query = urllib.parse.urlencode({"search": name, "per_page": 5})
        try:
            resp = _http("GET",
                         f"{base}/wp-json/wp/v2/{kind}?{query}", headers=headers)
        except Exception as exc:  # noqa: BLE001
            return [], f"{type(exc).__name__}: {exc}"
        if resp.status_code != 200:
            return [], f"{kind} lookup failed: HTTP {resp.status_code}"
        match = None
        try:
            for row in resp.json():
                if str(row.get("name") or "").lower() == name.lower():
                    match = row.get("id")
                    break
        except ValueError:
            return [], f"{kind} lookup returned non-JSON"
        if match is None:
            unknown.append(name)
        else:
            ids.append(int(match))
    note = f" (unknown {kind} skipped: {', '.join(unknown)})" if unknown else ""
    return ids, note


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    base, err = _base()
    ctx.log("info", "wordpress-publisher loaded — " +
                    (f"site {base}" if base else f"not configured: {err}"))


def on_unload(ctx) -> None:
    ctx.log("info", "wordpress-publisher unloaded")


# ------------------------------------------------------------- action
def action_wordpress_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `wordpress_post`:
    {title, content, status?, slug?, excerpt?, categories?, tags?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    user, pw = _creds()
    if not user or not pw:
        return False, ("app_user / app_password secrets are not set — create an "
                       "Application Password and fill both on the Plugins page")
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
    if len(content) > CONTENT_CAP or len(title) > TITLE_CAP:
        return False, (f"post too large: title {len(title)}/{TITLE_CAP}, "
                       f"content {len(content)}/{CONTENT_CAP} chars")
    status = str(params.get("status") or _cfg("default_status", "draft")).strip().lower()
    if status not in ("draft", "publish", "pending", "private"):
        return False, "status must be draft, publish, pending or private"
    body = {"title": title, "content": content, "status": status}
    slug = str(params.get("slug") or "").strip()
    if slug:
        body["slug"] = slug[:190]
    excerpt = str(params.get("excerpt") or "").strip()
    if excerpt:
        body["excerpt"] = excerpt[:500]
    headers = {"Authorization": _auth_header(), "Content-Type": "application/json"}
    notes = []
    categories = str(params.get("categories") or "").strip()
    if categories:
        ids, note = _resolve_terms(base, headers, "categories", categories)
        if note and "lookup failed" in note:
            return False, note
        if ids:
            body["categories"] = ids
        if note:
            notes.append(note)
    tags = str(params.get("tags") or "").strip()
    if tags:
        ids, note = _resolve_terms(base, headers, "tags", tags)
        if note and "lookup failed" in note:
            return False, note
        if ids:
            body["tags"] = ids
        if note:
            notes.append(note)
    ptype = (_cfg("post_type", "posts") or "posts").strip("/").strip()
    if not ptype.replace("_", "").replace("-", "").isalnum():
        return False, "post_type looks unsafe — use 'posts', 'pages' or a registered type"
    try:
        resp = _http("POST", f"{base}/wp-json/wp/v2/{ptype}", headers=headers,
                     json_body=body)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code not in (200, 201):
        return False, _scrub(f"wordpress HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "wordpress returned non-JSON"
    link = data.get("link") or ""
    post_id = data.get("id") or "?"
    CTX.log("info", f"wordpress_post -> {ptype} #{post_id} ({status})")
    tail = "".join(notes)
    return True, (f"created {status} post #{post_id}: {link}{tail}"
                  if link else f"created {status} post #{post_id}{tail}")
