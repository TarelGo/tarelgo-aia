# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — discord-publisher: content publishing via an incoming
webhook (Plugin API 1.2).

Role split (docs/SKILL_CONTRACTS.md): notify-hub is OPS traffic — alerts,
digests, patrol chatter. This plugin is CONTENT traffic — a message into
a Discord channel through the channel's own incoming webhook, the
simplest and most restricted Discord publishing credential (it can only
post into the one channel it belongs to — blast radius of a leaked
webhook is one channel, not one server).

Security posture:

- the webhook URL lives in the `webhook_url` secret (Fernet-encrypted
  at rest, decrypted only at call time) and is scrubbed from every
  error detail;
- the host of the webhook is checked against `allowed_hosts`
  (default: the official discord.com and legacy discordapp.com) — a
  prompt-injected tree cannot redirect the publisher at an attacker;
- `?wait=true` on every call so Discord answers with the message id —
  the run journal shows WHAT landed, not just "sent".

`{text}` in the content is replaced by the run's draft (`llm_output`),
the same convention kernel publish actions use.
"""
import threading

import httpx

CTX = None

DEFAULT_HOSTS = ("discord.com", "discordapp.com")
CONTENT_CAP = 1900          # Discord hard limit is 2000 — stay short of it
SEND_TIMEOUT_S = 15

_scrub_lock = threading.Lock()


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _webhook_url() -> str:
    try:
        return (CTX.secret("webhook_url") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret is a loud config error
        return ""


def _scrub(text: str) -> str:
    out = str(text)
    with _scrub_lock:
        url = _webhook_url()
    if url:
        out = out.replace(url, "***")
    return out[:400]


def host_allowed(host: str) -> bool:
    """Exact or `*.suffix` wildcard match against the admin allowlist."""
    host = (host or "").lower()
    if not host:
        return False
    for rule in _cfg("allowed_hosts", ", ".join(DEFAULT_HOSTS)).replace(";", ",").split(","):
        rule = rule.strip().lower()
        if not rule:
            continue
        if rule.startswith("*."):
            if host.endswith(rule[1:]):
                return True
        elif host == rule:
            return True
    return False


def _http(method: str, url: str, *, json_body=None, timeout: float = SEND_TIMEOUT_S):
    """The single HTTP seam — tests patch this."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, json=json_body)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    url = _webhook_url()
    ctx.log("info", "discord-publisher loaded — webhook content posts "
                    f"({'webhook configured' if url else 'webhook_url secret not set yet'})")


def on_unload(ctx) -> None:
    ctx.log("info", "discord-publisher unloaded")


# ------------------------------------------------------------- action
def action_discord_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `discord_post`:
    {content, title?, username?, avatar_url?, thread_id?, tts?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    url = _webhook_url()
    if not url:
        return False, "webhook_url secret is not set — paste the channel's incoming webhook"
    try:
        host = httpx.URL(url).host.lower()
    except Exception:  # noqa: BLE001
        return False, "webhook_url is not a valid URL"
    if not host_allowed(host):
        return False, (f"webhook host '{host[:60]}' is not in allowed_hosts — "
                       "edit the allowlist on the Plugins page")
    content = str(params.get("content") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or ""))
    content = content.strip()
    if not content:
        return False, "nothing to post: fill 'content' ({text} carries the draft)"
    title = str(params.get("title") or "").strip()
    if title:
        content = f"**{title}**\n{content}"
    if len(content) > CONTENT_CAP:
        return False, f"message too long for Discord: {len(content)} > {CONTENT_CAP} chars"
    body = {"content": content}
    username = str(params.get("username") or "").strip()
    if username:
        body["username"] = username[:80]
    avatar = str(params.get("avatar_url") or "").strip()
    if avatar:
        body["avatar_url"] = avatar
    thread = str(params.get("thread_id") or _cfg("default_thread_id") or "").strip()
    if thread:
        body["thread_id"] = thread
    if str(params.get("tts", "false")).lower() in ("1", "true", "yes", "on"):
        body["tts"] = True
    call_url = f"{url}{'&' if '?' in url else '?'}wait=true"
    try:
        resp = _http("POST", call_url, json_body=body)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code not in (200, 204):
        return False, _scrub(f"discord webhook HTTP {resp.status_code}: {resp.text[:150]}")
    msg_id = "?"
    try:
        msg_id = str(resp.json().get("id") or "?")
    except ValueError:
        pass
    CTX.log("info", f"discord_post -> {host[:30]} (message_id {msg_id})")
    return True, f"posted to Discord (message_id {msg_id})"
