# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — discord-comments: replies via the Discord Bot API
(Plugin API 1.2).

The `social.comment` contract adapter for Discord: one documented call,
`POST /v10/channels/{channel}/messages` with a `message_reference`
pointing at the target message. The sister module of
`discord-publisher` — but the plane is different and deliberate:

- `discord-publisher` posts through an **incoming webhook** — one URL,
  one channel, no identity. Leak radius of a webhook key is ONE channel.
- `discord-comments` replies through a **bot token** — replies carry an
  identity (the bot appears as a member, reactions and threads work),
  and a bot token is the bigger credential: it lives in a Fernet
  secret, is scrubbed from every error, and is revoked from the
  developer portal the moment something smells wrong.

Security posture: the API host is FIXED (discord.com, the documented
REST path); `default_channel_id` exists so a tree cannot be nudged into
replying somewhere new without an explicit param; message ids are
validated numerically; a deleted target FAILS the action.

`{text}` in the reply is replaced by the run's draft (`llm_output`).
"""
import httpx

CTX = None

API_BASE = "https://discord.com/api/v10"
TEXT_CAP = 2000           # Discord hard limit for message content
SEND_TIMEOUT_S = 15


def _cfg(key: str, default: str = "") -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001
        return default


def _scrub(text: str) -> str:
    """Never let the bot token leak into the event bell."""
    out = str(text)
    try:
        token = CTX.secret("bot_token") if CTX else ""
    except Exception:  # noqa: BLE001
        token = ""
    if token:
        out = out.replace(token, "***")
    return out[:400]


def _http(method: str, url: str, *, json_body=None,
          headers=None, timeout: float = SEND_TIMEOUT_S):
    """The single HTTP seam — tests patch this; the action never calls
    the network anywhere else."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, json=json_body, headers=headers)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", f"discord-comments loaded — bot replies via {API_BASE} "
                    "(fixed host); default channel "
                    + ("set" if _cfg("default_channel_id") else "NOT set"))


def on_unload(ctx) -> None:
    ctx.log("info", "discord-comments unloaded")


# ------------------------------------------------------------- action
def action_discord_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `discord_comment`: {target_id, text, channel_id?} —
    one reply via POST /channels/{id}/messages + message_reference."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        token = (CTX.secret("bot_token") or "").strip()
    except Exception:  # noqa: BLE001 — unset secret is a loud config error
        token = ""
    if not token:
        return False, "bot_token secret is not set — add it on the Plugins page"
    channel = str(params.get("channel_id")
                  or _cfg("default_channel_id") or "").strip()
    if not channel or not channel.isdigit():
        return False, ("no channel: fill the default_channel_id config or "
                       "pass the numeric 'channel_id' of the channel that "
                       "holds the target message")
    try:
        target = int(str(params.get("target_id") or "").strip())
    except (TypeError, ValueError):
        return False, ("param 'target_id' must be the numeric message id to "
                       "reply to (copy message id via developer mode)")
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not text:
        return False, "nothing to reply: fill 'text' ({text} carries the draft)"
    if len(text) > TEXT_CAP:
        return False, (f"reply too long for Discord: {len(text)} > "
                       f"{TEXT_CAP} chars")
    body = {"content": text,
            "message_reference": {"message_id": target, "type": 0}}
    headers = {"Authorization": f"Bot {token}"}
    try:
        resp = _http("POST", f"{API_BASE}/channels/{channel}/messages",
                     json_body=body, headers=headers)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code == 401:
        return False, "Discord rejected the bot token (401) — re-paste it "
    if resp.status_code == 403:
        return False, _scrub("Discord refused the reply (403): the bot lacks "
                             "View/Send Messages or Read Message History in "
                             f"channel {channel[:24]} — {resp.text[:120]}")
    if resp.status_code == 404:
        return False, (f"unknown channel or target message (404) in "
                       f"channel {channel[:24]} — deleted targets fail, "
                       "never fake a top-level post")
    if resp.status_code == 429:
        return False, _scrub("Discord rate limit hit (429) — slow down — "
                             f"{resp.text[:120]}")
    if resp.status_code != 200:
        return False, _scrub(f"messages HTTP {resp.status_code}: "
                             f"{resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "Discord returned non-JSON"
    msg_id = str(data.get("id") or "").strip()
    chan_id = str(data.get("channel_id") or channel).strip()
    guild = str(data.get("guild_id") or "").strip()
    where = guild or "@me"
    url = f"https://discord.com/channels/{where}/{chan_id}/{msg_id}" \
        if msg_id else ""
    CTX.log("info", f"discord_comment -> channel {chan_id[:24]} reply to "
                    f"{target} (message {msg_id[:24]})")
    return True, (f"replied in Discord: {url}" if url else
                  f"replied in Discord (message_id {msg_id or '?'})")
