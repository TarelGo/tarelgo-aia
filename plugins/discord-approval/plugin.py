# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — discord-approval transport plugin (Plugin API 1.1).

Free plugin. Brings the HITL approval queue to a Discord channel:

- announces every new `wait_approval` as a plain message;
- `!aia approve <id>` / `!aia reject <id>` / `!aia status` / `!aia help`
  resolve verdicts through the kernel-owned `ctx.approval_resolve()`;
- adds the `discord_send` tree action so any tree can post to the channel.

Transport: **plain REST polling** — GET .../channels/{id}/messages every
~10 s with the `after` cursor. No Gateway websocket (that would need a
persistent connection and a state machine), no interactions endpoint (that
would need a public URL). One or two HTTPS calls per cycle against
`discord.com`, everything through `ctx.http()`.

Security model (lightweight but strict):
- the bot token lives in the plugin `secrets` namespace (Fernet at rest)
  and travels only in the Authorization header — never in a URL, never in
  the event bell;
- only the configured `channel_id` is served;
- only `allowed_users` (comma-separated Discord user ids) can issue
  verdicts; everyone else who prefixes `!aia` gets one polite refusal;
- normal channel chatter is ignored — the bot reacts only to `!aia ...`;
- verdicts are attributed `discord:<user_id>` in the kernel journal;
- the poller is a daemon thread: the kernel is never blocked.

Setup (5 minutes): see README.md in this folder — Developer Portal bot,
Message Content intent, invite to the server, Developer-Mode channel id,
then the plugin walks you through `allowed_users` in-channel.
"""
import json
import threading
import time
from urllib.parse import urlencode

# ----------------------------------------------------------------- tuning
POLL_INTERVAL_S = 10    # one messages read per cycle (REST, not gateway)
APPROVAL_SCAN_S = 5     # how often the pending-approval queue is swept
MAX_BACKOFF_S = 30      # poller backoff ceiling on errors
API_BASE = "https://discord.com/api/v10"

HELP_TEXT = (
    "AIA approval transport (discord-approval plugin)\n"
    "!aia status — list pending approvals\n"
    "!aia approve <id> — approve a pending action\n"
    "!aia reject <id> — reject a pending action\n"
    "!aia help — this text\n"
    "Every verdict is recorded in the kernel journal with your user id. "
    "Silence never approves: unanswered approvals expire as REJECT.")

# ------------------------------------------------------------ module state
CTX = None
_stop = threading.Event()
_thread = None
_last_id = 0            # newest processed message snowflake (0 = first run)
_seen = set()           # approval ids already announced
_greeted = False        # "connected" notice sent once
_warned = set()         # users that already got the "not allowed" refusal


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str) -> str:
    return (CTX.config(key) or "").strip() if CTX else ""


def _token() -> str:
    try:
        return (CTX.secret("bot_token") or "").strip() if CTX else ""
    except Exception:  # noqa: BLE001 — unset/broken secret == idle plugin
        return ""


def _headers() -> dict:
    return {"Authorization": f"Bot {_token()}", "Content-Type": "application/json"}


def _allowed_users() -> set[int]:
    users = set()
    for part in (_cfg("allowed_users") or "").replace(" ", "").split(","):
        if part.isdigit():
            users.add(int(part))
    return users


# -------------------------------------------------------------- Discord API
def _request(method: str, url: str, payload: dict | None = None):
    """One REST call. Returns (json_value, error). JSON only."""
    body = json.dumps(payload) if payload is not None else None
    res = CTX.http(method, url, headers=_headers(), body=body)
    if not res.get("ok"):
        return None, res.get("error") or f"HTTP {res.get('status')}"
    try:
        return json.loads(res.get("text") or "null"), ""
    except ValueError:
        return None, "non-JSON response from Discord"


def _send(text: str) -> bool:
    ch = _cfg("channel_id")
    if not ch or not ch.isdigit():
        return False
    data, err = _request("POST", f"{API_BASE}/channels/{ch}/messages",
                         payload={"content": str(text)[:1900]})
    if err:
        CTX.log("warn", f"sendMessage failed: {err}")
        return False
    return True


# ------------------------------------------------------------ HITL commands
def _status_text() -> str:
    rows = CTX.approvals_pending()
    if not rows:
        return "No pending approvals — the herd is grazing quietly."
    lines = [f"Pending approvals: {len(rows)}"]
    for ap in rows[:10]:
        prompt = (ap.get("prompt") or "").replace("\n", " ")[:120]
        lines.append(
            f"#{ap['id']} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id')}\n"
            f"  {prompt}\n"
            f"  expires {ap.get('expires_at') or '-'} -> !aia approve {ap['id']} / !aia reject {ap['id']}")
    if len(rows) > 10:
        lines.append(f"... and {len(rows) - 10} more (see the admin journal)")
    return "\n".join(lines)


def _apply_verdict(aid: int, approved: bool, uid: int) -> None:
    """Background: one verdict, then the outcome as a second message."""
    label = "APPROVE" if approved else "REJECT"
    try:
        ok, detail = CTX.approval_resolve(aid, approved, by=f"discord:{uid}")
        CTX.log("info" if ok else "warn",
                f"verdict #{aid} {label} by discord:{uid}: {detail}")
        _send(f"#{aid} {label} -> {detail}")
    except Exception as exc:  # noqa: BLE001 — a failed verdict must still answer
        CTX.log("error", f"verdict #{aid} {label} failed: {type(exc).__name__}: {exc}")
        _send(f"#{aid} {label} -> verdict failed: {type(exc).__name__}")


def _verdict_cmd(args: list[str], approved: bool, uid: int) -> str:
    raw = (args[0] if args else "").lstrip("#")
    if not raw.isdigit():
        return "usage: !aia approve <approval id> (ids come from !aia status)"
    aid = int(raw)
    # Resolve on a worker thread: the resumed tree may run LLM calls, and
    # the channel must get its acknowledgement immediately.
    threading.Thread(target=_apply_verdict, args=(aid, approved, uid),
                     name="aia-discord-verdict", daemon=True).start()
    return (f"#{aid} {'APPROVE' if approved else 'REJECT'} accepted — "
            "resuming the run, the outcome lands here in a moment.")


# ------------------------------------------------------------ message intake
def _handle_message(msg: dict) -> None:
    author = msg.get("author") or {}
    if author.get("bot"):
        return  # never react to bots, including ourselves
    try:
        uid = int(author.get("id") or 0)
    except (TypeError, ValueError):
        return
    text = (msg.get("content") or "").strip()
    if not text or not text.lower().startswith("!aia"):
        return  # normal chatter stays invisible to the plugin

    if uid not in _allowed_users():
        # fail-closed: verdicts answer only to allowlisted ids; the
        # refusal is shouted onto the event bus so the security-audit
        # journal keeps the attempt with the user id
        try:
            CTX.event_emit("custom.discord.refused",
                           {"transport": "discord", "user_id": uid,
                            "note": "!aia command from non-allowlisted "
                                    "user refused"})
        except Exception:  # noqa: BLE001 — audit never breaks intake
            pass
        if uid not in _warned:
            _warned.add(uid)
            CTX.log("warn", f"!aia command from non-allowlisted user {uid} refused")
            _send(f"Not allowed: user {uid} is not in allowed_users of this "
                  "plugin. The admin can add the id on the Plugins page.")
        return

    parts = text.split()
    sub = (parts[1] if len(parts) > 1 else "help").lower()
    args = parts[2:]
    if sub in ("help", "start", "?"):
        _send(HELP_TEXT)
    elif sub == "status":
        _send(_status_text())
    elif sub in ("approve", "ok", "yes"):
        _send(_verdict_cmd(args, True, uid))
    elif sub in ("reject", "no"):
        _send(_verdict_cmd(args, False, uid))
    else:
        _send(f"Unknown command '!aia {sub[:32]}'. Try: !aia help")


# --------------------------------------------------------------- announcer
def _announce_pending() -> None:
    global _seen
    current = CTX.approvals_pending()
    ids = {ap["id"] for ap in current}
    for ap in current:
        if ap["id"] in _seen:
            continue
        prompt = (ap.get("prompt") or "").replace("\n", " ")[:300]
        sent = _send(
            f"PENDING #{ap['id']} | {ap.get('agent_name') or '?'} | run #{ap.get('run_id')}\n"
            f"{prompt}\n"
            f"expires: {ap.get('expires_at') or '-'}\n"
            f"reply: !aia approve {ap['id']} | !aia reject {ap['id']}")
        if sent:
            _seen.add(ap["id"])
    _seen &= ids  # prune resolved/expired ids so the set cannot grow


# ------------------------------------------------------------------- poller
def _read_messages() -> None:
    """One REST read per cycle. First run only marks the cursor (no history
    replay); then `after=<last_id>` yields every new message ascending."""
    global _last_id
    ch = _cfg("channel_id")
    if not ch or not ch.isdigit():
        return
    if _last_id:
        data, err = _request(
            "GET", f"{API_BASE}/channels/{ch}/messages?"
            + urlencode({"limit": 10, "after": _last_id}))
        if err:
            raise RuntimeError(err)
        for msg in data or []:  # ascending order with `after`
            _last_id = max(_last_id, int(msg.get("id") or 0))
            _handle_message(msg)
    else:
        data, err = _request("GET", f"{API_BASE}/channels/{ch}/messages?limit=5")
        if err:
            raise RuntimeError(err)
        for msg in data or []:
            _last_id = max(_last_id, int(msg.get("id") or 0))


def _loop() -> None:
    global _greeted
    last_scan = 0.0
    err_streak = 0
    while not _stop.is_set():
        try:
            if not _token() or not _cfg("channel_id"):
                _stop.wait(5)  # idle until the admin finishes the setup
                continue
            if not _greeted:
                # one-line proof that the send path works after setup
                if _send("AIA approval transport connected to this channel "
                         "(discord-approval plugin). Pending approvals will be "
                         "announced here. Try: !aia help"):
                    _greeted = True
            now = time.time()
            if now - last_scan >= APPROVAL_SCAN_S:
                _announce_pending()
                last_scan = now
            _read_messages()
            err_streak = 0
            _stop.wait(POLL_INTERVAL_S)
        except Exception as exc:  # noqa: BLE001 — the poller never dies
            err_streak += 1
            if err_streak == 1 or err_streak % 10 == 0:
                CTX.log("error", f"poller cycle failed (streak {err_streak}): "
                                 f"{type(exc).__name__}: {exc}")
            _stop.wait(min(2 + err_streak, MAX_BACKOFF_S))


# -------------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX, _stop, _thread, _last_id, _seen, _greeted, _warned
    CTX = ctx
    _stop = threading.Event()
    _last_id = 0
    _seen = set()
    _greeted = False
    _warned = set()
    _thread = threading.Thread(target=_loop, name="aia-plugin-discord", daemon=True)
    _thread.start()
    ctx.log("info", "discord-approval loaded — REST polling against "
                    "discord.com, no gateway websocket, no public endpoint")


def on_unload(ctx) -> None:
    global _thread
    _stop.set()
    t, _thread = _thread, None
    if t and t.is_alive():
        t.join(timeout=POLL_INTERVAL_S + 1)
    ctx.log("info", "discord-approval unloaded — poller stopped")


# ------------------------------------------------------------------- action
def action_send(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `discord_send`: post a message to the configured channel."""
    if CTX is None:
        return False, "plugin context is not initialized"
    msg = (params.get("message") or "(empty)").replace(
        "{text}", run_ctx.get("llm_output", ""))[:1900]
    if _send(msg):
        return True, "sent to Discord channel"
    return False, "sendMessage failed — see the event bell"
