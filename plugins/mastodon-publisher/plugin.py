# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — mastodon-publisher: content publishing to Mastodon
(Plugin API 1.2).

One action, the whole documented REST surface the job needs:
`POST /api/v1/statuses` with a Bearer token. The adapter adds what the
platform genuinely has — visibility, language, content warnings, reply
threading — and honestly refuses what it does not (no titles, no slugs;
a `title` param is prepended as the first line instead).

Security posture:

- the token lives in the `access_token` secret (Fernet-encrypted at
  rest, decrypted only at call time), scrubbed from every error;
- the instance is admin-configured, so the target is DOUBLY guarded:
  `instance_url` must be set AND its host must appear in `allowed_hosts`
  — a prompt-injected tree cannot aim the publisher at an attacker host;
- an **Idempotency-Key** header (stable hash of title+body) rides every
  call: a tree retried by the scheduler cannot flood the timeline with
  duplicates — the instance answers with the SAME post, the run journal
  stays honest;
- plain HTTP is refused everywhere except loopback (a dev instance).

`{text}` in the status is replaced by the run's draft (`llm_output`),
the same convention kernel publish actions use.
"""
import hashlib

import httpx

CTX = None

STATUS_TIMEOUT_S = 20


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _token() -> str:
    try:
        return (CTX.secret("access_token") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    tok = _token()
    if tok:
        out = out.replace(tok, "***")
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
    """(https base url, error). Loopback http is tolerated for dev."""
    raw = _cfg("instance_url")
    if not raw:
        return "", "instance_url is not set — fill it on the Plugins page"
    try:
        parts = httpx.URL(raw)
    except Exception:  # noqa: BLE001
        return "", "instance_url is not a valid URL"
    host = (parts.host or "").lower()
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        pass  # loopback dev instance
    else:
        return "", "instance_url must be https (plain http only for loopback)"
    if not host_allowed(host):
        return "", (f"instance host '{host[:60]}' is not in allowed_hosts — "
                    "add it on the Plugins page")
    return str(parts).rstrip("/"), ""


def _http(method: str, url: str, *, headers=None, json_body=None,
          timeout: float = STATUS_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, headers=headers, json=json_body)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    base, err = _base()
    ctx.log("info", "mastodon-publisher loaded — " +
                    (f"instance {base}" if base else f"not configured: {err}"))


def on_unload(ctx) -> None:
    ctx.log("info", "mastodon-publisher unloaded")


# ------------------------------------------------------------- action
def action_mastodon_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `mastodon_post`:
    {status, title?, visibility?, language?, sensitive?, spoiler_text?,
     in_reply_to_id?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    token = _token()
    if not token:
        return False, "access_token secret is not set — add it on the Plugins page"
    base, err = _base()
    if not base:
        return False, err
    status = str(params.get("status") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not status:
        return False, "nothing to post: fill 'status' ({text} carries the draft)"
    title = str(params.get("title") or "").strip()
    if title:
        status = f"{title}\n\n{status}"     # Mastodon has no titles — first line
    try:
        max_chars = max(60, min(2000, int(_cfg("max_chars", "500"))))
    except ValueError:
        max_chars = 500
    if len(status) > max_chars:
        return False, (f"status too long for this instance: {len(status)} > "
                       f"{max_chars} chars (max_chars config)")
    body = {"status": status}
    visibility = str(params.get("visibility") or _cfg("default_visibility", "public"))
    if visibility in ("public", "unlisted", "private", "direct"):
        body["visibility"] = visibility
    language = str(params.get("language") or _cfg("default_language") or "").strip()
    if language:
        body["language"] = language[:8]
    if str(params.get("sensitive", "false")).lower() in ("1", "true", "yes", "on"):
        body["sensitive"] = True
    spoiler = str(params.get("spoiler_text") or "").strip()
    if spoiler:
        body["spoiler_text"] = spoiler[:200]
        body.setdefault("sensitive", True)
    reply_to = str(params.get("in_reply_to_id") or "").strip()
    if reply_to:
        body["in_reply_to_id"] = reply_to
    idem = hashlib.sha1(f"{title}|{status}".encode(),
                 usedforsecurity=False).hexdigest()
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": idem,
               "Content-Type": "application/json"}
    try:
        resp = _http("POST", f"{base}/api/v1/statuses", headers=headers, json_body=body)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code == 429:
        return False, ("instance rate limit hit (HTTP 429) — "
                       "the scheduler window is too tight")
    if resp.status_code != 200:
        return False, _scrub(f"mastodon HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "mastodon returned non-JSON"
    url = data.get("url") or ""
    CTX.log("info", f"mastodon_post -> {visibility} (id {str(data.get('id'))[:20]})")
    return True, f"posted to Mastodon: {url}" if url else "posted to Mastodon"
