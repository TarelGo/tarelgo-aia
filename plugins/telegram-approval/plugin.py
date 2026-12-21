# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — telegram-approval transport plugin (Plugin API 1.1).

Free plugin. Brings the HITL approval queue to a Telegram chat:

- announces every new `wait_approval` as a plain message;
- `approve <id>` / `reject <id>` / `status` / `help` commands resolve the
  verdicts through the kernel-owned `ctx.approval_resolve()` capability;
- adds the `telegram_send` tree action so any tree can post to the chat.

Transport: **long polling** (`getUpdates` with a 15 s hold) — no webhook,
no public endpoint, no open ports, no extra dependencies. One HTTPS call
per cycle against `api.telegram.org`, everything through `ctx.http()`.

Security model (lightweight but strict):
- the bot token lives in the plugin `secrets` namespace (Fernet at rest),
  never logged — every error string is scrubbed before it reaches the bell;
- only the configured `chat_id` is served; messages from any other chat
  are dropped silently;
- only `allowed_users` (comma-separated Telegram user ids) can issue
  verdicts; everyone else gets one polite refusal and an event-bell entry;
- verdicts are attributed `telegram:<user_id>` in the kernel journal;
- the poller is a daemon thread: the kernel is never blocked, and disabling
  the plugin stops it within one poll cycle.

Setup (2 minutes): enable the plugin, paste the BotFather token into the
`bot_token` secret, write any message to the bot — it replies with the
exact `chat_id` / `allowed_users` values to paste into the config. See
README.md in this folder for the full walkthrough.
"""
import json
import threading
import time
from urllib.parse import urlencode

# ----------------------------------------------------------------- tuning
POLL_HOLD_S = 15        # Telegram long-poll hold (< ctx.http cap of 20 s)
HTTP_TIMEOUT_S = 17     # network slack on top of the hold
APPROVAL_SCAN_S = 5     # how often the pending-approval queue is swept
IDLE_SLEEP_S = 2        # pause between empty poll cycles
MAX_BACKOFF_S = 30      # poller backoff ceiling on errors

HELP_TEXT = (
    "AIA approval transport (telegram-approval plugin)\n"
    "status — list pending approvals\n"
    "approve <id> — approve a pending action\n"
    "reject <id> — reject a pending action\n"
    "help — this text\n"
    "Every verdict is recorded in the kernel journal with your user id. "
    "Silence never approves: unanswered approvals expire as REJECT.")

# ------------------------------------------------------------ module state
CTX = None
_stop = threading.Event()
_thread = None
_offset = 0             # last update_id + 1
_seen = set()           # approval ids already announced
_greeted = False        # "connected" notice sent once
_hinted = set()         # chats that already got the setup hint
_warned = set()         # users that already got the "not allowed" refusal


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str) -> str:
    return (CTX.config(key) or "").strip() if CTX else ""


def _token() -> str:
    try:
        return (CTX.secret("bot_token") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset/broken secret == idle plugin
        return ""


def _scrub(text: str) -> str:
    """Never let the token leak into the event bell via error strings."""
    token = _token()
    return text.replace(token, "***") if token else text


def _allowed_users() -> set[int]:
    users = set()
    for part in (_cfg("allowed_users") or "").replace(" ", "").split(","):
        if part.isdigit():
            users.add(int(part))
    return users


# ------------------------------------------------------------- Telegram API
def _api(method: str, payload: dict | None = None,
         params: dict | None = None, timeout: float = HTTP_TIMEOUT_S):
    """One call to api.telegram.org. Returns (result, error)."""
    token = _token()
    if not token:
        return None, "no bot token — set the bot_token secret on the Plugins page"
    url = f"https://api.telegram.org/bot{token}/{method}"
    if params:
        url += "?" + urlencode(params)
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    res = CTX.http("POST" if payload is not None else "GET", url,
                   headers=headers,
                   body=json.dumps(payload) if payload is not None else None,
                   timeout=timeout)
    if not res.get("ok"):
        return None, _scrub(res.get("error") or f"HTTP {res.get('status')}")
    try:
        data = json.loads(res.get("text") or "{}")
    except ValueError:
        return None, "non-JSON response from Telegram"
    if not data.get("ok"):
        return None, f"Telegram API: {data.get('description') or 'unknown error'}"
    return data.get("result"), ""


def _send(text: str, chat_id=None) -> bool:
    chat = chat_id if chat_id not in (None, "") else _cfg("chat_id")
    if not chat:
        return False
    if isinstance(chat, str):
        try:
            chat = int(chat)
        except ValueError:
            pass  # @channelname style stays a string
    result, err = _api("sendMessage", payload={"chat_id": chat, "text": str(text)[:4000]})
    if err:
        CTX.log("warn", f"sendMessage failed: {err}")
        return False
    return True


# ------------------------------------------------------------ HITL commands
def _status_text() -> str:
    rows = CTX.approvals_pending()
    if not rows:
        return "No pending approvals — the pride is resting quietly."
    lines = [f"Pending approvals: {len(rows)}"]
    for ap in rows[:10]:
        prompt = (ap.get("prompt") or "").replace("\n", " ")[:120]
        lines.append(
            f"#{ap['id']} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id')}\n"
            f"  {prompt}\n"
            f"  expires {ap.get('expires_at') or '-'} -> approve {ap['id']} / reject {ap['id']}")
    if len(rows) > 10:
        lines.append(f"... and {len(rows) - 10} more (see the admin journal)")
    return "\n".join(lines)


def _apply_verdict(aid: int, approved: bool, uid: int) -> None:
    """Background: one verdict, then the outcome as a second message."""
    label = "APPROVE" if approved else "REJECT"
    try:
        ok, detail = CTX.approval_resolve(aid, approved, by=f"telegram:{uid}")
        CTX.log("info" if ok else "warn",
                f"verdict #{aid} {label} by telegram:{uid}: {detail}")
        _send(f"#{aid} {label} -> {detail}")
    except Exception as exc:  # noqa: BLE001 — a failed verdict must still answer
        CTX.log("error", f"verdict #{aid} {label} failed: {type(exc).__name__}: {exc}")
        _send(f"#{aid} {label} -> verdict failed: {type(exc).__name__}")


def _verdict_cmd(args: list[str], approved: bool, uid: int) -> str:
    raw = (args[0] if args else "").lstrip("#")
    if not raw.isdigit():
        return "usage: approve <approval id> (ids come from status)"
    aid = int(raw)
    # Resolve on a worker thread: the resumed tree may run LLM calls, and
    # the chat must get its acknowledgement immediately.
    threading.Thread(target=_apply_verdict, args=(aid, approved, uid),
                     name="aia-tg-verdict", daemon=True).start()
    return (f"#{aid} {'APPROVE' if approved else 'REJECT'} accepted — "
            "resuming the run, the outcome lands here in a moment.")


# ------------------------------------------------------------ message intake
def _handle_message(msg: dict) -> None:
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    uid = (msg.get("from") or {}).get("id") or 0
    text = (msg.get("text") or "").strip()
    if not text or chat_id is None:
        return

    cfg_chat = _cfg("chat_id")
    if not cfg_chat:
        # Setup hint: answer the very first message with the exact values.
        if str(chat_id) not in _hinted:
            _hinted.add(str(chat_id))
            _send(
                "AIA setup (telegram-approval): I got your message. Finish the "
                "setup on the Plugins page — config values for this plugin:\n"
                f"chat_id = {chat_id}\n"
                f"allowed_users = {uid}\n"
                "Then send: status", chat_id=chat_id)
            CTX.log("info",
                    f"setup hint sent to chat {chat_id} (user {uid}) — "
                    "paste chat_id/allowed_users into the plugin config")
        return

    if str(chat_id) != cfg_chat:
        return  # not our chat: drop silently, never even log the content

    if uid not in _allowed_users():
        if uid not in _warned:
            _warned.add(uid)
            CTX.log("warn", f"command from non-allowlisted user {uid} "
                            f"in chat {chat_id} refused")
            _send(f"Not allowed: user {uid} is not in allowed_users of this "
                  "plugin. The admin can add the id on the Plugins page.",
                  chat_id=chat_id)
        return

    parts = text.split()
    cmd = parts[0].lstrip("/").split("@")[0].lower()
    args = parts[1:]
    if cmd in ("help", "start", "?"):
        _send(HELP_TEXT, chat_id=chat_id)
    elif cmd == "status":
        _send(_status_text(), chat_id=chat_id)
    elif cmd in ("approve", "ok", "yes"):
        _send(_verdict_cmd(args, True, uid), chat_id=chat_id)
    elif cmd in ("reject", "no"):
        _send(_verdict_cmd(args, False, uid), chat_id=chat_id)
    else:
        _send(f"Unknown command '{cmd[:32]}'. Try: help", chat_id=chat_id)


# --------------------------------------------------------------- announcer
def _announce_pending() -> None:
    global _seen
    current = CTX.approvals_pending()
    ids = {ap["id"] for ap in current}
    for ap in current:
        if ap["id"] in _seen:
            continue
        # v0.4.2: proposals carry the full draft — announce up to 1500
        # chars so the Architect can actually read what he approves.
        prompt = (ap.get("prompt") or "").replace("\n", " ")[:1500]
        sent = _send(
            f"PENDING #{ap['id']} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id')}\n"
            f"{prompt}\n"
            f"expires: {ap.get('expires_at') or '-'}\n"
            f"reply: approve {ap['id']} | reject {ap['id']}")
        if sent:
            _seen.add(ap["id"])
    _seen &= ids  # prune resolved/expired ids so the set cannot grow


# ------------------------------------------------------------------- poller
def _loop() -> None:
    global _offset, _greeted
    last_scan = 0.0
    err_streak = 0
    while not _stop.is_set():
        try:
            if not _token() or not _cfg("chat_id"):
                _stop.wait(5)  # idle until the admin finishes the setup
                continue
            if not _greeted:
                # one-line proof that token + chat work after the setup
                if _send("AIA approval transport connected to this chat "
                         "(telegram-approval plugin). Pending approvals will be "
                         "announced here. Try: status"):
                    _greeted = True
            now = time.time()
            if now - last_scan >= APPROVAL_SCAN_S:
                _announce_pending()
                last_scan = now
            updates, err = _api("getUpdates", params={
                "timeout": POLL_HOLD_S,
                "offset": _offset,
                "allowed_updates": '["message"]',
            })
            if err:
                err_streak += 1
                if err_streak == 1 or err_streak % 10 == 0:
                    CTX.log("error", f"getUpdates failed (streak {err_streak}): {err}")
                _stop.wait(min(2 + err_streak, MAX_BACKOFF_S))
                continue
            err_streak = 0
            for u in updates or []:
                _offset = int(u.get("update_id") or 0) + 1
                msg = u.get("message")
                if msg:
                    _handle_message(msg)
            if not updates:
                _stop.wait(IDLE_SLEEP_S)
        except Exception as exc:  # noqa: BLE001 — the poller never dies
            CTX.log("error", f"poller cycle failed: {type(exc).__name__}: {exc}")
            _stop.wait(10)


# -------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX, _stop, _thread, _offset, _seen, _greeted, _hinted, _warned
    CTX = ctx
    _stop = threading.Event()
    _offset = 0
    _seen = set()
    _greeted = False
    _hinted = set()
    _warned = set()
    _thread = threading.Thread(target=_loop, name="aia-plugin-telegram", daemon=True)
    _thread.start()
    ctx.log("info", "telegram-approval loaded — long polling against "
                    "api.telegram.org, no webhook, no open ports")


def on_unload(ctx) -> None:
    global _thread
    _stop.set()
    t, _thread = _thread, None
    if t and t.is_alive():
        t.join(timeout=POLL_HOLD_S // 2 + 1)
    ctx.log("info", "telegram-approval unloaded — poller stopped")


# ------------------------------------------------------------------- action
def action_send(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `telegram_send`: post a message to the configured chat."""
    if CTX is None:
        return False, "plugin context is not initialized"
    msg = (params.get("message") or "(empty)").replace(
        "{text}", run_ctx.get("llm_output", ""))[:3800]
    chat_override = (params.get("chat_id") or "").strip()
    if chat_override.isdigit() or (chat_override.startswith("-")
                                   and chat_override[1:].isdigit()):
        chat_id: object = int(chat_override)
    else:
        chat_id = chat_override or None
    if _send(msg, chat_id=chat_id):
        return True, f"sent to Telegram ({chat_id or 'configured chat'})"
    return False, "sendMessage failed — see the event bell"
