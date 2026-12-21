# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — telegram-comments: replies in a channel's discussion
group via the Bot API (Plugin API 1.2).

The `social.comment` contract adapter for Telegram. A channel post's
comments physically live in the channel's **linked discussion group**;
a reply is one documented call — `sendMessage` with
`reply_to_message_id` pointed at that group's message. The adapter is
the sister module of `telegram-publisher` (same security posture, same
seam, CONTENT traffic — ops stays with notify-hub):

- the token lives in the `bot_token` secret (Fernet-encrypted at rest,
  decrypted only at call time) and never appears in details — every
  error is scrubbed before it reaches the event bell;
- the default host `api.telegram.org` is fixed; a self-hosted Bot API
  server is allowed only when its host is listed in `allowed_hosts`;
- `discussion_chat_id` defaults to the admin's config so a tree cannot
  be tricked into commenting somewhere new without an explicit param;
- a deleted/unknown target message FAILS the action (no
  allow_sending_without_reply): a comment tree that silently posts
  top-level messages is a bug you cannot debug from the bell.

`{text}` in the reply is replaced by the run's draft (`llm_output`).
"""
import httpx

CTX = None

DEFAULT_API_BASE = "https://api.telegram.org"
DEFAULT_HOST = "api.telegram.org"
TEXT_CAP = 4000           # Telegram hard limit is 4096 — stay short of it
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


def _api_base() -> tuple[str, str]:
    """(base url, error). The default host needs no allowlist; anything
    else must be explicitly allowed."""
    base = (_cfg("api_base", DEFAULT_API_BASE) or DEFAULT_API_BASE).rstrip("/")
    try:
        host = httpx.URL(base).host.lower()
    except Exception:  # noqa: BLE001
        return "", f"api_base is not a valid URL: {_scrub(base)}"
    if host == DEFAULT_HOST:
        return base, ""
    if host_allowed(host):
        return base, ""
    return "", (f"api_base host '{host[:60]}' is not allowed — list it in "
                "allowed_hosts on the Plugins page")


def _http(method: str, url: str, *, json_body=None, timeout: float = SEND_TIMEOUT_S):
    """The single HTTP seam — tests patch this; the action never calls
    the network anywhere else."""
    with httpx.Client(timeout=timeout) as client:
        return client.request(method, url, json=json_body)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    base, err = _api_base()
    chat = _cfg("discussion_chat_id")
    ctx.log("info", "telegram-comments loaded — discussion-group replies "
                    f"({base or 'api_base misconfigured: ' + err}, "
                    f"discussion chat {'set' if chat else 'NOT set'})")


def on_unload(ctx) -> None:
    ctx.log("info", "telegram-comments unloaded")


# ------------------------------------------------------------- action
def action_tg_comment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tg_comment`: {target_id, text, chat_id?} — one reply
    in the discussion group via sendMessage + reply_to_message_id."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        token = (CTX.secret("bot_token") or "").strip()
    except Exception:  # noqa: BLE001 — unset secret is a loud config error
        token = ""
    if not token:
        return False, "bot_token secret is not set — add it on the Plugins page"
    chat = str(params.get("chat_id") or _cfg("discussion_chat_id") or "").strip()
    if not chat:
        return False, ("no discussion chat: fill the discussion_chat_id "
                       "config (the channel's linked group) or pass 'chat_id'")
    try:
        target = int(str(params.get("target_id") or "").strip())
    except (TypeError, ValueError):
        return False, ("param 'target_id' must be the numeric message id in "
                       "the discussion group (from the comment's "
                       "/t/<group>/<id> link)")
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or "")).strip()
    if not text:
        return False, "nothing to reply: fill 'text' ({text} carries the draft)"
    if len(text) > TEXT_CAP:
        return False, (f"reply too long for Telegram: {len(text)} > "
                       f"{TEXT_CAP} chars")
    parse_mode = str(params.get("parse_mode") or _cfg("parse_mode", "HTML")).strip()
    body = {"chat_id": chat, "text": text, "reply_to_message_id": target}
    if parse_mode and parse_mode.lower() != "none":
        body["parse_mode"] = parse_mode
    preview = params.get("disable_preview", _cfg("disable_preview", "true"))
    if str(preview).lower() in ("1", "true", "yes", "on"):
        body["link_preview_options"] = {"is_disabled": True}
    if str(params.get("silent", _cfg("silent", "false"))).lower() in \
            ("1", "true", "yes", "on"):
        body["disable_notification"] = True
    base, err = _api_base()
    if not base:
        return False, err
    url = f"{base}/bot{token}/sendMessage"
    try:
        resp = _http("POST", url, json_body=body)
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, _scrub(f"{type(exc).__name__}: {exc}")
    if resp.status_code != 200:
        return False, _scrub(f"telegram HTTP {resp.status_code}: {resp.text[:150]}")
    try:
        data = resp.json()
    except ValueError:
        return False, "telegram returned non-JSON"
    if not data.get("ok"):
        return False, _scrub(f"telegram API: {data.get('description') or 'unknown error'}")
    msg_id = (data.get("result") or {}).get("message_id", "?")
    CTX.log("info", f"tg_comment -> {chat[:20]} reply to {target} "
                    f"(message_id {msg_id})")
    return True, (f"replied in the discussion group (message_id {msg_id}, "
                  f"reply_to {target})")
