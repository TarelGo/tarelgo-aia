# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — vk-publisher: content publishing on VKontakte
(Plugin API 1.2).

One documented endpoint does the whole content job:
`wall.post` against the fixed host `api.vk.com` (the `v` API version is
pinned in the config so a VK changelog never surprises a scheduled
tree). The adapter adds what VK genuinely has — group vs user walls,
posting as the group, attachments, `publish_date` for scheduled posts
(the seed of a future content-calendar runner) — and honestly refuses
what it does not (no drafts on the wall API: a `status: draft` param is
an explicit refusal, keep the HITL `wait_approval` pattern instead).

Security posture:

- the token lives in the `access_token` secret (Fernet-encrypted at
  rest, decrypted only at call time), scrubbed from every error; it
  needs only the `wall` (+ `photos` for attachments) scope;
- the host is HARD-CODED to api.vk.com — a prompt-injected tree cannot
  aim the publisher, and therefore the token, at an attacker host;
- the default `owner_id` comes from the admin config, so a tree cannot
  be tricked into posting somewhere new without an explicit param.

`{text}` in the message is replaced by the run's draft (`llm_output`),
the same convention kernel publish actions use.
"""
import httpx

CTX = None

API_HOST = "https://api.vk.com"
MESSAGE_CAP = 15000        # VK wall message hard cap is 16000 — stay short
CALL_TIMEOUT_S = 20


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


def _http(method: str, url: str, *, data=None, timeout: float = CALL_TIMEOUT_S):
    """The single HTTP seam — tests patch this. VK takes classic form
    bodies (application/x-www-form-urlencoded), not JSON."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, data=data)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "vk-publisher loaded — wall.post against the fixed "
                    f"host api.vk.com (v {_cfg('api_version', '5.199')})")


def on_unload(ctx) -> None:
    ctx.log("info", "vk-publisher unloaded")


# ------------------------------------------------------------- action
def action_vk_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `vk_post`:
    {owner_id?, message, title?, attachments?, from_group?, publish_date?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    token = _token()
    if not token:
        return False, "access_token secret is not set — add it on the Plugins page"
    owner = str(params.get("owner_id") or _cfg("default_owner_id") or "").strip()
    if not owner:
        return False, ("no owner_id: fill default_owner_id on the Plugins page "
                       "(groups are NEGATIVE ids, users are positive)")
    message = str(params.get("message") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not message:
        return False, "nothing to post: fill 'message' ({text} carries the draft)"
    title = str(params.get("title") or "").strip()
    if title:
        message = f"{title}\n\n{message}"     # VK walls have no title field
    if len(message) > MESSAGE_CAP:
        return False, f"message too long for VK: {len(message)} > {MESSAGE_CAP} chars"
    status = str(params.get("status") or "").strip().lower()
    if status and status != "publish":
        return False, ("VK's wall API has no drafts — drop 'status' and use a "
                       "wait_approval node before vk_post instead")
    body = {
        "owner_id": owner,
        "message": message,
        "access_token": token,
        "v": _cfg("api_version", "5.199"),
    }
    from_group = str(params.get("from_group", _cfg("default_from_group", "true")))
    body["from_group"] = "1" if str(from_group).lower() in ("1", "true", "yes", "on") else "0"
    attachments = str(params.get("attachments") or "").strip()
    if attachments:
        body["attachments"] = attachments[:1000]
    publish_date = str(params.get("publish_date") or "").strip()
    if publish_date:
        try:
            ts = int(publish_date)
            if ts <= 0:
                raise ValueError
            if ts < 60:
                raise ValueError
            body["publish_date"] = str(ts)
        except ValueError:
            return False, ("publish_date must be a positive unix timestamp "
                           "in the future")
    try:
        resp = _http("POST", f"{API_HOST}/method/wall.post", data=body)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code != 200:
        return False, _scrub(f"vk HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "vk returned non-JSON"
    err = (data.get("error") or {}).get("error_msg")
    if err:
        return False, _scrub(f"vk API: {err}")
    post_id = ((data.get("response") or {}).get("post_id"))
    if post_id is None:
        return False, "vk returned no post_id"
    link = f"https://vk.com/wall{owner}_{post_id}"
    CTX.log("info", f"vk_post -> wall{owner} (post_id {post_id})")
    return True, f"posted to VK: {link}"
