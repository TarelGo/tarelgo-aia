# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — telegram-publisher: content publishing via the Bot API
(Plugin API 1.2).

Role split (docs/SKILL_CONTRACTS.md): notify-hub is OPS traffic — alerts,
digests, patrol chatter, with retries and a queue. This plugin is CONTENT
traffic — a formatted post into a channel or group, exactly once, with
the formatting the channel deserves (HTML, MarkdownV2, preview control,
silent mode). A scheduled announcement tree is `generate_text` ->
`utm_build` -> `tg_post`, human-in-the-loop via a `wait_approval` node
before the publish.

Security posture:

- the token lives in the `bot_token` secret (Fernet-encrypted at rest,
  decrypted only at call time) and never appears in details — every
  error is scrubbed before it reaches the event bell;
- the default host `api.telegram.org` is fixed; a self-hosted Bot API
  server (useful for files over 50 MB, or air-gapped installs) is
  allowed only when its host is listed in `allowed_hosts` — a
  prompt-injected tree cannot aim the publisher at an attacker;
- `chat_id` defaults to the admin's config so a tree cannot be tricked
  into posting somewhere new without an explicit param.

`{text}` in the message is replaced by the run's draft (`llm_output`),
the same convention kernel publish actions use.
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
    ctx.log("info", "telegram-publisher loaded — content posts via Bot API "
                    f"({base or 'api_base misconfigured: ' + err})")


def on_unload(ctx) -> None:
    ctx.log("info", "telegram-publisher unloaded")


# ------------------------------------------------------------- action
def action_tg_post(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tg_post`:
    {chat_id?, text, title?, parse_mode?, disable_preview?, silent?}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    try:
        token = (CTX.secret("bot_token") or "").strip()
    except Exception:  # noqa: BLE001 — unset secret is a loud config error
        token = ""
    if not token:
        return False, "bot_token secret is not set — add it on the Plugins page"
    chat = str(params.get("chat_id") or _cfg("chat_id") or "").strip()
    if not chat:
        return False, "no chat_id: fill the plugin config or pass 'chat_id'"
    text = str(params.get("text") or "").replace(
        "{text}", str(run_ctx.get("llm_output") or ""))
    text = text.strip()
    if not text:
        return False, "nothing to post: fill 'text' ({text} carries the draft)"
    title = str(params.get("title") or "").strip()
    if title:
        # HTML (the default) can bold the headline safely; the Markdown
        # flavors would need entity escaping — they get a plain first line.
        if (params.get("parse_mode") or _cfg("parse_mode", "HTML")) == "HTML":
            text = f"<b>{title}</b>\n\n{text}"
        else:
            text = f"{title}\n\n{text}"
    if len(text) > TEXT_CAP:
        return False, f"post too long for Telegram: {len(text)} > {TEXT_CAP} chars"
    parse_mode = str(params.get("parse_mode") or _cfg("parse_mode", "HTML")).strip()
    body = {"chat_id": chat, "text": text}
    if parse_mode and parse_mode.lower() != "none":
        body["parse_mode"] = parse_mode
    preview = params.get("disable_preview", _cfg("disable_preview", "true"))
    if str(preview).lower() in ("1", "true", "yes", "on"):
        body["link_preview_options"] = {"is_disabled": True}
    if str(params.get("silent", _cfg("silent", "false"))).lower() in ("1", "true", "yes", "on"):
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
    CTX.log("info", f"tg_post -> {chat[:20]} (message_id {msg_id})")
    return True, f"posted to Telegram (message_id {msg_id})"
