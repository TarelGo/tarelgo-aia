# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — telegram-link: the full assistant bot (Plugin API 2.2).

The pride in your pocket. One Telegram bot that does everything the
transport did — and everything the task/pride hooks unlocked:

  /help /start          this menu
  /status               pending approvals + the pride roster (roles, states,
                        active task counts) + the run state (kill switch,
                        paused squads) — via ctx.approvals_pending(),
                        ctx.pride_control("state") and ctx.pride_list()
  /task <id>            last runs of one task — via ctx.tasks_status()
  /ask <question>       submits a REAL kernel task for the configured agent:
                        generate_text -> tl_send, the answer lands in THIS
                        chat (custom trees via ask_tree_json)
  /remind <when> <text> HH:MM (today, or tomorrow when past), +Nm, +Nh —
                        persisted in the fs-jailed data dir, fired by the
                        poller loop, message lands in the chat
  /approvals            the pending queue with full drafts (v0.4.2 style)
  approve <id> / reject <id> / ok / no — HITL verdicts through
                        ctx.approval_resolve(), attributed telegram:<uid>
  /stop                 v0.8.0: KILL SWITCH from the phone — the whole
                        pride stops (ctx.pride_control, pride permission)
  /go                   release the kill switch
  /squads               squad list with pause state
  /squad <name> off|on  pause/release ONE squad — the forum swarm rests,
                        the hunter team keeps working
  plain text            polite pointer to /help (or an announce of pending
                        work if the user has never seen the menu)

Transport: long polling (getUpdates, 15 s hold) — no webhook, no public
endpoint, no open ports. Uses config.TG_API_BASE (AIA_TG_API_BASE), so a
self-hosted Bot API server works too.

IMPORTANT — one token, one poller: Telegram serves getUpdates to a single
consumer. If you enable telegram-link, DISABLE telegram-approval (or use a
second bot for it). A 409 Conflict is detected and explained in the bell;
the kernel survives either way (both plugins just degrade — never the
kernel).

Security model (identical to telegram-approval): the token lives in the
plugin secrets namespace (Fernet at rest) and is scrubbed from every error;
only the configured chat is served; only allowed_users may issue commands;
verdicts are attributed `telegram:<uid>`; the poller is a daemon thread.
"""
import json
import threading
import time
from pathlib import Path

import httpx

from aia import config as _kcfg

# ----------------------------------------------------------------- tuning
POLL_HOLD_S = 15        # Telegram long-poll hold (< ctx.http cap of 20 s)
HTTP_TIMEOUT_S = 17     # network slack on top of the hold
APPROVAL_SCAN_S = 5     # how often the pending-approval queue is swept
IDLE_SLEEP_S = 2        # pause between empty poll cycles
MAX_BACKOFF_S = 30      # poller backoff ceiling on errors
REMINDER_CAP = 50       # max reminders kept on file
REMINDERS_FILE = "reminders.json"

HELP_TEXT = (
    "AIA assistant bot (telegram-link plugin)\n"
    "/status — approvals + the pride roster\n"
    "/task <id> — last runs of one task\n"
    "/ask <question> — ask the pride's AI, the answer lands here\n"
    "/remind <HH:MM | +30m | +2h> <text> — a reminder in this chat\n"
    "/remind — list pending reminders\n"
    "/approvals — pending human verdicts (full drafts)\n"
    "approve <id> / reject <id> — resolve a verdict\n"
    "/stop — KILL SWITCH: the whole pride stops (v0.8.0)\n"
    "/go — release the kill switch\n"
    "/squads — squad list with pause state\n"
    "/squad <name> off|on — pause/release ONE squad (the forum swarm rests,\n"
    "the hunters keep working); bare /squad <name> shows its state\n"
    "Every verdict and every pride lever is recorded in the kernel journal "
    "with your user id. Silence never approves: unanswered approvals expire "
    "as REJECT.")

# ------------------------------------------------------------ module state
CTX = None
_stop = threading.Event()
_thread = None
_offset = 0
_seen = set()            # approval ids already announced
_greeted = False
_hinted = set()
_warned = set()
_conflict_reported = False
_reminders = None        # list of {"ts": epoch, "text": str} or None (unloaded)


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str) -> str:
    return (CTX.config(key) or "").strip() if CTX else ""


def _token() -> str:
    try:
        return (CTX.secret("bot_token") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset/broken secret == idle plugin
        return ""


def _scrub(text: str) -> str:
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
    """One Bot API call against config.TG_API_BASE. Returns (result, error).

    Own httpx connection instead of ctx.http(): the Bot API base is
    runtime-configurable (AIA_TG_API_BASE — self-hosted Bot API servers,
    or a stub), and ctx.http can only call statically whitelisted hosts —
    the same trade-off net-doctor made, with the same trust model.
    """
    token = _token()
    if not token:
        return None, "no bot token — set the bot_token secret on the Plugins page"
    base = (_kcfg.TG_API_BASE or "https://api.telegram.org").rstrip("/")
    url = f"{base}/bot{token}/{method}"
    try:
        with httpx.Client(timeout=timeout) as c:
            if payload is not None:
                r = c.post(url, headers={"Content-Type": "application/json"},
                           content=json.dumps(payload))
            else:
                r = c.get(url, params=params or {})
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return None, _scrub(f"{type(exc).__name__}: {exc}")
    if r.status_code != 200:
        return None, _scrub(f"HTTP {r.status_code}: {r.text[:150]}")
    try:
        data = r.json()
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
    result, err = _api("sendMessage",
                       payload={"chat_id": chat, "text": str(text)[:4000]})
    if err:
        CTX.log("warn", f"sendMessage failed: {err}")
        return False
    return True


# ------------------------------------------------------------- reminders
def _reminders_path() -> Path:
    return Path(CTX.data_path(REMINDERS_FILE))


def _load_reminders() -> list[dict]:
    global _reminders
    if _reminders is not None:
        return _reminders
    try:
        data = json.loads(_reminders_path().read_text(encoding="utf-8"))
        _reminders = data if isinstance(data, list) else []
    except (FileNotFoundError, ValueError):
        _reminders = []
    return _reminders


def _save_reminders(rows: list[dict]) -> None:
    global _reminders
    _reminders = rows
    tmp = Path(str(_reminders_path()) + ".tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    tmp.replace(_reminders_path())


def _parse_when(when: str) -> int | None:
    """HH:MM (today, tomorrow when past) | +Nm | +Nh -> epoch seconds."""
    now = time.time()
    when = when.strip().lower()
    if when.startswith("+"):
        try:
            if when.endswith("m"):
                return now + int(when[1:-1]) * 60
            if when.endswith("h"):
                return now + int(when[1:-1]) * 3600
        except ValueError:
            return None
        return None
    try:
        hh, mm = when.split(":")
        hh, mm = int(hh), int(mm)
    except ValueError:
        return None
    if not (0 <= hh < 24 and 0 <= mm < 60):
        return None
    lt = time.localtime(now)
    target = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, hh, mm, 0,
                          lt.tm_wday, lt.tm_yday, -1))
    if target <= now:
        target += 86400  # past today -> tomorrow
    return target


def _fire_due() -> None:
    """Send every due reminder, then drop it. Runs inside the poller loop."""
    rows = _load_reminders()
    now = time.time()
    due = [r for r in rows if float(r.get("ts") or 0) <= now]
    if not due:
        return
    keep = [r for r in rows if float(r.get("ts") or 0) > now]
    _save_reminders(keep)
    for r in due:
        _send(f"REMINDER: {str(r.get('text') or '')[:500]}")
        CTX.log("info", f"reminder fired: {str(r.get('text') or '')[:80]}")


# ------------------------------------------------------------- commands
def _status_text() -> str:
    rows = CTX.approvals_pending()
    out = []
    if rows:
        out.append(f"Pending approvals: {len(rows)}")
        for ap in rows[:5]:
            prompt = (ap.get("prompt") or "").replace("\n", " ")[:100]
            out.append(f"  #{ap['id']} | {ap.get('agent_name') or '?'} | "
                       f"{prompt} -> approve {ap['id']} / reject {ap['id']}")
        if len(rows) > 5:
            out.append(f"  ... and {len(rows) - 5} more (/approvals)")
    else:
        out.append("No pending approvals — the pride is resting quietly.")
    # v0.8.0: the pride's run state rides /status too — a stopped pride is
    # visible BEFORE the admin starts wondering why nothing runs.
    try:
        st = CTX.pride_control("state")
        if st["kill_switch"]:
            out.append("KILL SWITCH ON — nothing runs until /go")
        if st["paused_squads"]:
            out.append("Paused squads: " + ", ".join(st["paused_squads"]))
    except Exception as exc:  # noqa: BLE001 — status must survive an old kernel
        out.append(f"(pride state unavailable: {type(exc).__name__})")
    roster = CTX.pride_list()
    role_of = {"aia": "Prime", "aiki": "Hunter", "neuro": "Advisor"}
    out.append(f"Pride ({len(roster)}):")
    for ag in roster[:12]:
        squad = f" · {ag['squad']}" if ag.get("squad") else ""
        out.append(f"  {ag['name']} [{role_of.get(ag['breed'], ag['breed'])}] "
                   f"{ag['status']}{squad} · {ag['active_tasks']} active")
    return "\n".join(out)


# --------------------------------------------------- pride levers (v0.8.0)
def _levers_text() -> str:
    st = CTX.pride_control("state")
    out = ["Kill switch: " + ("ON (nothing runs — /go releases it)"
                              if st["kill_switch"] else "off")]
    out.append("Paused squads: " + (", ".join(st["paused_squads"]) if st["paused_squads"]
                                    else "none"))
    squads = sorted({(ag.get("squad") or "").strip() for ag in CTX.pride_list()
                     if (ag.get("squad") or "").strip()})
    out.append("Squads: " + (", ".join(squads) if squads
                             else "none yet — label agents in the Pride form"))
    out.append("Levers: /stop · /go · /squad <name> off|on")
    return "\n".join(out)


def _squad_cmd(args: list[str], uid: int) -> str:
    if not args:
        return ("usage: /squad <name> off|on — pause/release ONE squad; "
                "bare /squad <name> shows its state; /squads lists all")
    name = args[0]
    action = args[1].lower() if len(args) > 1 else ""
    if action in ("off", "pause"):
        st = CTX.pride_control("squad_pause", squad=name, by=f"telegram:{uid}")
        return (f"Squad '{name}' PAUSED — its agents skip the schedule. "
                f"Paused now: {', '.join(st['paused_squads']) or 'none'}")
    if action in ("on", "resume", "go"):
        st = CTX.pride_control("squad_resume", squad=name, by=f"telegram:{uid}")
        return (f"Squad '{name}' RELEASED — the team follows its schedule again. "
                f"Paused now: {', '.join(st['paused_squads']) or 'none'}")
    if not action:
        st = CTX.pride_control("state")
        paused = name.lower() in [s.lower() for s in st["paused_squads"]]
        return (f"Squad '{name}': " + ("PAUSED — /squad " + name + " on releases it"
                                       if paused else
                                       "running — /squad " + name + " off pauses it"))
    return "usage: /squad <name> off|on"


def _task_text(args: list[str]) -> str:
    raw = (args[0] if args else "").lstrip("#")
    if not raw.isdigit():
        return "usage: /task <task id>"
    st = CTX.tasks_status(int(raw), limit=5)
    if not st.get("ok"):
        return f"task #{raw}: {st.get('error', 'not found')}"
    t = st.get("task") or {}
    lines = [f"Task #{t.get('id')} '{t.get('name')}' — {t.get('status')}"]
    for r in st.get("runs") or []:
        lines.append(f"  run #{r.get('id')} {r.get('mode')} {r.get('status')} "
                     f"({r.get('started_at') or '-'})"
                     + (f" err: {str(r.get('error') or '')[:80]}"
                        if r.get("error") else ""))
    return "\n".join(lines)


def _ask(question: str, uid: int) -> str:
    agent_cfg = _cfg("ask_agent_id")
    if not agent_cfg.isdigit():
        return "ask_agent_id is not set — configure it on the Plugins page first"
    agent_id = int(agent_cfg)
    custom = _cfg("ask_tree_json")
    if custom:
        try:
            tree = json.loads(custom)
        except ValueError:
            return "ask_tree_json is not valid JSON — fix it on the Plugins page"
    else:
        tree = {"op": "THEN", "items": [
            {"act": "generate_text", "params": {
                "prompt": ("Answer the question briefly, clearly and honestly. "
                           "Question:\n" + question[:1500])}},
            {"act": "tl_send", "params": {"message": "{text}"}},
        ]}
    ok, detail = CTX.tasks_submit(agent_id, f"ask from telegram (user {uid})",
                                  tree)
    return detail if ok else f"/ask refused: {detail}"


def _remind_cmd(args: list[str], chat_id) -> str:
    rows = _load_reminders()
    if not args:
        if not rows:
            return ("No pending reminders. Usage: /remind 18:30 <text> "
                    "or /remind +30m <text>")
        lines = ["Pending reminders:"]
        for i, r in enumerate(rows[:20], 1):
            lines.append(f"  {i}. {time.strftime('%Y-%m-%d %H:%M', time.localtime(float(r['ts'])))}"
                         f" — {str(r['text'])[:80]}")
        return "\n".join(lines)
    when, text = args[0], " ".join(args[1:]).strip()
    if not text:
        return "add the text: /remind 18:30 check the forum"
    ts = _parse_when(when)
    if ts is None:
        return f"cannot parse '{when[:20]}' — use HH:MM, +30m or +2h"
    if len(rows) >= REMINDER_CAP:
        return f"reminder list is full ({REMINDER_CAP}) — clear some first"
    rows.append({"ts": ts, "text": text[:500]})
    _save_reminders(rows)
    return (f"Reminder set for "
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(ts))}: {text[:200]}")


def _approvals_text() -> str:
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


# ------------------------------------------------------------ HITL verdicts
def _apply_verdict(aid: int, approved: bool, uid: int) -> None:
    label = "APPROVE" if approved else "REJECT"
    try:
        ok, detail = CTX.approval_resolve(aid, approved, by=f"telegram:{uid}")
        CTX.log("info" if ok else "warn",
                f"verdict #{aid} {label} by telegram:{uid}: {detail}")
        _send(f"#{aid} {label} -> {detail}")
    except Exception as exc:  # noqa: BLE001 — a failed verdict must still answer
        CTX.log("error", f"verdict #{aid} {label} failed: "
                         f"{type(exc).__name__}: {exc}")
        _send(f"#{aid} {label} -> verdict failed: {type(exc).__name__}")


def _verdict_cmd(args: list[str], approved: bool, uid: int) -> str:
    raw = (args[0] if args else "").lstrip("#")
    if not raw.isdigit():
        return "usage: approve <approval id> (ids come from /approvals)"
    aid = int(raw)
    threading.Thread(target=_apply_verdict, args=(aid, approved, uid),
                     name="aia-tgl-verdict", daemon=True).start()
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
        if str(chat_id) not in _hinted:
            _hinted.add(str(chat_id))
            _send(
                "AIA setup (telegram-link): I got your message. Finish the "
                "setup on the Plugins page — config values for this plugin:\n"
                f"chat_id = {chat_id}\n"
                f"allowed_users = {uid}\n"
                "Then send: /help", chat_id=chat_id)
            CTX.log("info",
                    f"setup hint sent to chat {chat_id} (user {uid}) — "
                    "paste chat_id/allowed_users into the plugin config")
        return

    if str(chat_id) != cfg_chat:
        return  # not our chat: drop silently, never even log the content

    if uid not in _allowed_users():
        # fail-closed: verdicts and levers answer only to allowlisted ids;
        # the refusal is also shouted onto the event bus so the
        # security-audit journal keeps the attempt with the user id
        try:
            CTX.event_emit("custom.telegram.refused",
                           {"transport": "telegram", "user_id": uid,
                            "chat_id": chat_id,
                            "note": "command from non-allowlisted user "
                                    "refused"})
        except Exception:  # noqa: BLE001 — audit never breaks intake
            pass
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
    elif cmd in ("status", "approvals") and cmd == "approvals":
        _send(_approvals_text(), chat_id=chat_id)
    elif cmd == "status":
        _send(_status_text(), chat_id=chat_id)
    elif cmd == "task":
        _send(_task_text(args), chat_id=chat_id)
    elif cmd == "ask":
        q = text.split(None, 1)
        if len(q) < 2 or not q[1].strip():
            _send("usage: /ask <question>", chat_id=chat_id)
        else:
            _send(_ask(q[1].strip(), uid), chat_id=chat_id)
    elif cmd == "remind":
        _send(_remind_cmd(args, chat_id), chat_id=chat_id)
    elif cmd == "stop":
        # v0.8.0: the kill switch from the phone. The allowlist above is the
        # gate — only the admin's user ids ever get here; the flip lands in
        # the event bell and the audit trail with the actor.
        st = CTX.pride_control("stop_all", by=f"telegram:{uid}")
        _send("KILL SWITCH ENGAGED — the whole pride stops. "
              "Runs in flight finish; nothing new starts. /go releases it."
              + ("" if not st["paused_squads"] else
                 f"\nPaused squads: {', '.join(st['paused_squads'])}"), chat_id=chat_id)
    elif cmd == "go":
        st = CTX.pride_control("resume_all", by=f"telegram:{uid}")
        _send("Kill switch released — the pride may run again."
              + ("" if not st["paused_squads"] else
                 f"\nStill paused squads: {', '.join(st['paused_squads'])} "
                 "(/squad <name> on, or the Patrol page)"), chat_id=chat_id)
    elif cmd in ("squads", "levers"):
        _send(_levers_text(), chat_id=chat_id)
    elif cmd == "squad":
        _send(_squad_cmd(args, uid), chat_id=chat_id)
    elif cmd in ("approve", "ok", "yes"):
        _send(_verdict_cmd(args, True, uid), chat_id=chat_id)
    elif cmd in ("reject", "no"):
        _send(_verdict_cmd(args, False, uid), chat_id=chat_id)
    else:
        _send(f"Unknown command '{cmd[:32]}'. Try: /help", chat_id=chat_id)


# --------------------------------------------------------------- announcer
def _announce_pending() -> None:
    global _seen
    current = CTX.approvals_pending()
    ids = {ap["id"] for ap in current}
    for ap in current:
        if ap["id"] in _seen:
            continue
        prompt = (ap.get("prompt") or "").replace("\n", " ")[:1500]
        sent = _send(
            f"PENDING #{ap['id']} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id')}\n"
            f"{prompt}\n"
            f"expires: {ap.get('expires_at') or '-'}\n"
            f"reply: approve {ap['id']} | reject {ap['id']}")
        if sent:
            _seen.add(ap["id"])
    _seen &= ids


# ------------------------------------------------------------------- poller
def _loop() -> None:
    global _offset, _greeted, _conflict_reported
    last_scan = 0.0
    err_streak = 0
    while not _stop.is_set():
        try:
            if not _token() or not _cfg("chat_id"):
                _stop.wait(5)  # idle until the admin finishes the setup
                continue
            if not _greeted:
                if _send("AIA assistant bot connected (telegram-link plugin). "
                         "Try: /help"):
                    _greeted = True
            now = time.time()
            if now - last_scan >= APPROVAL_SCAN_S:
                _announce_pending()
                _fire_due()
                last_scan = now
            updates, err = _api("getUpdates", params={
                "timeout": POLL_HOLD_S,
                "offset": _offset,
                "allowed_updates": '["message"]',
            })
            if err:
                err_streak += 1
                if ("409" in err or "Conflict" in err) and not _conflict_reported:
                    _conflict_reported = True
                    CTX.log("error", "getUpdates 409 Conflict: another consumer "
                                     "polls this bot token (telegram-approval "
                                     "with the same token?). Use EITHER "
                                     "telegram-link OR telegram-approval per token.")
                elif err_streak == 1 or err_streak % 10 == 0:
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
    global _conflict_reported, _reminders
    CTX = ctx
    _stop = threading.Event()
    _offset = 0
    _seen = set()
    _greeted = False
    _hinted = set()
    _warned = set()
    _conflict_reported = False
    _reminders = None
    _load_reminders()
    _thread = threading.Thread(target=_loop, name="aia-plugin-telegram-link", daemon=True)
    _thread.start()
    ctx.log("info", f"telegram-link loaded — assistant bot online "
                    f"({len(_load_reminders())} reminder(s) on file), "
                    "long polling, no webhook, no open ports")


def on_unload(ctx) -> None:
    global _thread
    _stop.set()
    t, _thread = _thread, None
    if t and t.is_alive():
        t.join(timeout=POLL_HOLD_S // 2 + 1)
    ctx.log("info", "telegram-link unloaded — poller stopped, reminders kept on file")


# ------------------------------------------------------------------- action
def action_tl_send(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `tl_send`: post a message to the configured chat."""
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
