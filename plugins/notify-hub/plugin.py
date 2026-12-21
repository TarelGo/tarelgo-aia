# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — notify-hub: TarelGo Notify Hub (Plugin API 1.3).

The pride's single notification dispatcher. One queue, four channels:

    telegram   — Bot API sendMessage (self-hosted Bot API supported)
    discord    — one incoming webhook POST per channel
    smtp       — plain-text mail through the admin's own SMTP account
    discourse  — a personal message (archetype private_message) via the
                 admin API key of the forum

Trees call ONE action — notify_send — and the hub does the rest: dedupe,
queueing in SQLite inside the kernel-jailed data dir, delivery on a worker
thread, exponential-ish retries with backoff, honest per-message status,
queue stats for patrol trees. Other plugins do NOT need their own courier:
a webhook-hub "task" tree can end in notify_send, a discourse-bridge digest
tree can end in notify_send — composition happens in Action Trees, never in
plugin-to-plugin code.

channels_json secret (Fernet-encrypted, edited on the Plugins page):

    {
      "telegram":  [{"id": "main", "token": "123:ABC", "chat_id": "111",
                     "api_base": "https://api.telegram.org"}],
      "discord":   [{"id": "mods", "webhook_url": "https://discord.com/..."}],
      "smtp":      [{"id": "mail", "host": "smtp.example.com", "port": 587,
                     "user": "bot@example.com", "password": "***",
                     "to": "admin@example.com", "mode": "starttls"}],
      "discourse": [{"id": "pm", "base_url": "http://127.0.0.1:8800",
                     "api_key": "***", "username": "system",
                     "target_usernames": "architect"}]
    }

Every section is optional; ids are yours. Targets are runtime-configured,
so the plugin opens its own sockets/httpx connections instead of ctx.http()
(the same trust model as net-doctor: permissions gate capabilities, humans
read manifests before enabling).

Why a queue instead of send-and-forget: a patrol tree must not stall on a
slow SMTP relay; a delivery that hits a 500 must come back; and the admin
must see WHAT was sent, to where, and what failed — in one place.
"""
import email.message
import hashlib
import json
import smtplib
import sqlite3
import ssl
import threading
import time
from contextlib import closing

import httpx

CTX = None

WORKER_SLEEP_S = 2          # idle pause between queue sweeps
SEND_TIMEOUT_S = 8          # per-delivery timeout (one round <= 20 s budget)
TELEGRAM_TEXT_CAP = 3900
DISCORD_TEXT_CAP = 1900
DISCOURSE_TITLE_CAP = 250
DEDUPE_WINDOW_H = 24        # same (channel|title|text) within this window -> skip
DB_NAME = "notify.db"

TYPES = ("telegram", "discord", "smtp", "discourse")

_lock = threading.Lock()
_stop = threading.Event()
_thread = None


# ------------------------------------------------------------- tiny helpers
def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return (CTX.config(key) or "").strip() or default
    except Exception:  # noqa: BLE001 — config trouble must not kill the hub
        return default


def _int_cfg(key: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(_cfg(key, str(default)))))
    except ValueError:
        return default


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _store(run_ctx: dict, value: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["notify"] = value
    except Exception:  # noqa: BLE001 — a bad run ctx must not crash the action
        pass


def _scrub(text: str) -> str:
    """Never let channel credentials leak into the event bell."""
    out = str(text)
    for entry in _channels_all():
        for secretish in (entry.get("token"), entry.get("password"),
                          entry.get("api_key"), entry.get("webhook_url")):
            if secretish:
                out = out.replace(str(secretish), "***")
    return out[:400]


# ------------------------------------------------------------- channels
def _load_channels() -> dict:
    raw = ""
    try:
        raw = CTX.secret("channels_json") if CTX else ""
    except Exception:  # noqa: BLE001 — unset secret == empty hub
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for t in TYPES:
        entries = data.get(t)
        if not isinstance(entries, list):
            continue
        clean = [e for e in entries if isinstance(e, dict) and e.get("id")]
        if clean:
            out[t] = clean
    return out


def _channels_all() -> list[dict]:
    data = _load_channels()
    flat = []
    for t in TYPES:
        for e in data.get(t) or []:
            e = dict(e)
            e["_type"] = t
            flat.append(e)
    return flat


def _pick_channel(ref: str) -> tuple[dict | None, str]:
    """Resolve 'channel' -> concrete entry. Accepts an exact id ('mail') or a
    type name ('smtp' -> the first smtp entry). Empty -> default_channel
    config, else the first channel of any type."""
    all_ch = _channels_all()
    if not all_ch:
        return None, "no channels configured — fill the channels_json secret"
    ref = (ref or _cfg("default_channel", "")).strip()
    if not ref:
        return all_ch[0], ""
    for e in all_ch:
        if e.get("id") == ref:
            return e, ""
    for e in all_ch:
        if e["_type"] == ref:
            return e, ""
    return None, f"channel '{ref[:40]}' not found in channels_json"


# ------------------------------------------------------------- queue (SQLite)
def _db() -> sqlite3.Connection:
    path = CTX.data_path(DB_NAME)
    con = sqlite3.connect(path, timeout=15)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    return con


def _init_db() -> None:
    with closing(_db()) as con, con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS messages("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " ts TEXT DEFAULT (datetime('now')), channel_id TEXT, ctype TEXT,"
            " title TEXT DEFAULT '', text TEXT DEFAULT '', tag TEXT DEFAULT '',"
            " dedupe TEXT DEFAULT '', attempts INTEGER DEFAULT 0,"
            " next_attempt REAL DEFAULT 0,"
            " status TEXT DEFAULT 'pending',"   # pending|sent|failed|skipped
            " detail TEXT DEFAULT '', sent_at TEXT)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_msg_status "
                    "ON messages(status, next_attempt)")
        con.execute("CREATE TABLE IF NOT EXISTS dedupe("
                    " hash TEXT PRIMARY KEY, ts TEXT)")
        con.execute("CREATE INDEX IF NOT EXISTS idx_dedupe_ts ON dedupe(ts)")


def _enqueue(channel: dict, title: str, text: str, tag: str, dedupe: str) -> tuple[bool, str]:
    h = hashlib.sha1(
        f"{channel['id']}|{title}|{text}|{dedupe}".encode(),
        usedforsecurity=False).hexdigest()
    window_cut = time.strftime(
        "%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - DEDUPE_WINDOW_H * 3600))
    with closing(_db()) as con, con:
        con.execute("DELETE FROM dedupe WHERE ts < ?", [window_cut])
        row = con.execute("SELECT ts FROM dedupe WHERE hash=?", [h]).fetchone()
        if row:
            return True, (f"Skipped duplicate (same message went out at "
                          f"{row['ts']}, window {DEDUPE_WINDOW_H}h)")
        cap = _int_cfg("queue_max", 500, 1, 10000)
        pending = con.execute(
            "SELECT COUNT(*) c FROM messages WHERE status='pending'").fetchone()["c"]
        if pending >= cap:
            return False, f"queue is full ({pending}/{cap}) — refusing to enqueue"
        con.execute(
            "INSERT INTO messages(channel_id, ctype, title, text, tag, dedupe)"
            " VALUES(?,?,?,?,?,?)",
            [channel["id"], channel["_type"], title[:500], text[:6000],
             tag[:60], h])
        con.execute("INSERT INTO dedupe(hash, ts) VALUES(?,?)", [h, _now()])
    return True, "queued"


# ------------------------------------------------------------- senders
def _send_telegram(ch: dict, title: str, text: str) -> tuple[bool, str]:
    token = str(ch.get("token") or "").strip()
    chat = str(ch.get("chat_id") or "").strip()
    if not token or not chat:
        return False, "telegram channel needs token + chat_id"
    base = str(ch.get("api_base") or "https://api.telegram.org").rstrip("/")
    body = f"*{title}*\n\n{text}" if title else text
    try:
        with httpx.Client(timeout=SEND_TIMEOUT_S) as c:
            r = c.post(f"{base}/bot{token}/sendMessage",
                       json={"chat_id": chat, "text": body[:TELEGRAM_TEXT_CAP]})
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"{type(exc).__name__}: {exc}"
    if r.status_code != 200:
        return False, f"telegram HTTP {r.status_code}: {r.text[:150]}"
    try:
        data = r.json()
    except ValueError:
        return False, "telegram returned non-JSON"
    if not data.get("ok"):
        return False, f"telegram API: {data.get('description') or 'unknown error'}"
    return True, "sent"


def _send_discord(ch: dict, title: str, text: str) -> tuple[bool, str]:
    url = str(ch.get("webhook_url") or "").strip()
    if not url:
        return False, "discord channel needs webhook_url"
    content = f"**{title}**\n{text}" if title else text
    try:
        with httpx.Client(timeout=SEND_TIMEOUT_S) as c:
            r = c.post(url, json={"content": content[:DISCORD_TEXT_CAP]})
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    if r.status_code not in (200, 204):
        return False, f"discord webhook HTTP {r.status_code}: {r.text[:150]}"
    return True, "sent"


def _send_smtp(ch: dict, title: str, text: str) -> tuple[bool, str]:
    host = str(ch.get("host") or "").strip()
    to = str(ch.get("to") or "").strip()
    if not host or not to:
        return False, "smtp channel needs host + to"
    user = str(ch.get("user") or "").strip()
    password = str(ch.get("password") or "")
    mode = str(ch.get("mode") or "starttls").strip().lower()
    port = int(ch.get("port") or (465 if mode == "ssl" else 587))
    msg = email.message.EmailMessage()
    msg["From"] = user or to
    msg["To"] = to
    msg["Subject"] = (title or "TarelGo Notify Hub")[:200]
    msg.set_content(text[:20000])
    try:
        if mode == "ssl":
            smtp = smtplib.SMTP_SSL(host, port, timeout=SEND_TIMEOUT_S)
        else:
            smtp = smtplib.SMTP(host, port, timeout=SEND_TIMEOUT_S)
        try:
            if mode == "starttls":
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
            if user and password:
                smtp.login(user, password)
            smtp.send_message(msg)
        finally:
            try:
                smtp.quit()
            except Exception:  # noqa: BLE001 — closing must never mask the result
                pass
    except Exception as exc:  # noqa: BLE001 — SMTP errors are results
        return False, f"{type(exc).__name__}: {exc}"
    return True, "sent"


def _send_discourse(ch: dict, title: str, text: str) -> tuple[bool, str]:
    base = str(ch.get("base_url") or "").rstrip("/")
    key = str(ch.get("api_key") or "").strip()
    username = str(ch.get("username") or "system").strip()
    targets = str(ch.get("target_usernames") or "").strip()
    if not base or not key or not targets:
        return False, "discourse channel needs base_url + api_key + target_usernames"
    headers = {"Api-Key": key, "Api-Username": username,
               "Content-Type": "application/json"}
    body = {"title": (title or "TarelGo Notify Hub")[:DISCOURSE_TITLE_CAP],
            "raw": text[:30000], "archetype": "private_message",
            "target_usernames": targets}
    try:
        with httpx.Client(timeout=SEND_TIMEOUT_S) as c:
            r = c.post(f"{base}/posts.json", json=body, headers=headers)
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    if r.status_code != 200:
        return False, f"discourse HTTP {r.status_code}: {r.text[:150]}"
    try:
        pid = r.json().get("id")
    except ValueError:
        pid = "?"
    return True, f"PM posted (post #{pid})"


SENDERS = {"telegram": _send_telegram, "discord": _send_discord,
           "smtp": _send_smtp, "discourse": _send_discourse}


# ------------------------------------------------------------- worker
def _deliver_one(row) -> None:
    ch = None
    for e in _channels_all():
        if e.get("id") == row["channel_id"]:
            ch = e
            break
    if ch is None:
        ok, detail = False, f"channel '{row['channel_id']}' vanished from channels_json"
    else:
        try:
            ok, detail = SENDERS[ch["_type"]](ch, row["title"], row["text"])
        except Exception as exc:  # noqa: BLE001 — a sender bug is a failed message
            ok, detail = False, f"{type(exc).__name__}: {exc}"
    max_retry = _int_cfg("max_retry", 3, 1, 20)
    backoff = _int_cfg("retry_backoff_s", 10, 1, 600)
    with closing(_db()) as con, con:
        if ok:
            con.execute("UPDATE messages SET status='sent', detail=?, sent_at=? "
                        "WHERE id=?", [detail[:300], _now(), row["id"]])
            tag = f" [{row['tag']}]" if row["tag"] else ""
            CTX.log("info", f"#{row['id']} -> {row['channel_id']} "
                           f"({row['ctype']}){tag}: {detail}")
            return
        attempts = int(row["attempts"] or 0) + 1
        if attempts >= max_retry:
            con.execute("UPDATE messages SET status='failed', attempts=?, detail=? "
                        "WHERE id=?", [attempts, detail[:300], row["id"]])
            CTX.log("error", f"#{row['id']} FAILED after {attempts} attempt(s) "
                             f"via {row['channel_id']}: {_scrub(detail)}")
        else:
            con.execute(
                "UPDATE messages SET attempts=?, next_attempt=?, detail=? "
                "WHERE id=?",
                [attempts, time.time() + backoff * attempts, detail[:200], row["id"]])
            CTX.log("warn", f"#{row['id']} delivery round {attempts}/{max_retry} "
                            f"failed, will retry: {_scrub(detail)}")


def _prune() -> None:
    keep_days = _int_cfg("keep_days", 7, 1, 365)
    cut = time.strftime("%Y-%m-%dT%H:%M:%S",
                        time.localtime(time.time() - keep_days * 86400))
    with closing(_db()) as con, con:
        con.execute("DELETE FROM messages WHERE status IN ('sent','failed','skipped') "
                    "AND ts < ?", [cut])


def _loop() -> None:
    while not _stop.is_set():
        try:
            row = None
            now = time.time()
            with closing(_db()) as con:
                row = con.execute(
                    "SELECT * FROM messages WHERE status='pending' AND next_attempt <= ? "
                    "ORDER BY id LIMIT 1", [now]).fetchone()
            if row is None:
                _prune()
                _stop.wait(WORKER_SLEEP_S)
                continue
            _deliver_one(row)
        except Exception as exc:  # noqa: BLE001 — the worker never dies
            try:
                CTX.log("error", f"worker cycle failed: {type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001
                pass
            _stop.wait(5)


# ------------------------------------------------------------- hooks
def on_load(ctx) -> None:
    global CTX, _stop, _thread
    CTX = ctx
    _stop = threading.Event()
    _init_db()
    _thread = threading.Thread(target=_loop, name="aia-plugin-notify-hub", daemon=True)
    _thread.start()
    ch = _channels_all()
    ctx.log("info", f"notify-hub loaded — {len(ch)} channel(s) "
                    f"({', '.join(sorted({e['_type'] for e in ch})) or 'none configured'}), "
                    "queue in the fs-jailed data dir")


def on_unload(ctx) -> None:
    global _thread
    _stop.set()
    t, _thread = _thread, None
    if t and t.is_alive():
        t.join(timeout=WORKER_SLEEP_S + 1)
    ctx.log("info", "notify-hub unloaded — worker stopped, queue keeps its state")


# ------------------------------------------------------------- actions
def action_notify_send(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `notify_send`:
    {channel?, title, text, tag?, dedupe?} — queue one notification."""
    if CTX is None:
        return False, "plugin context is not initialized"
    ch, err = _pick_channel(str(params.get("channel") or ""))
    if ch is None:
        return False, err
    title = str(params.get("title") or "").strip()
    text = str(params.get("text") or "").strip()
    if not text and not title:
        return False, "nothing to send: fill 'title' or 'text'"
    tag = str(params.get("tag") or "").strip()
    dedupe = str(params.get("dedupe") or "").strip()
    ok, detail = _enqueue(ch, title, text, tag, dedupe)
    if not ok:
        return False, detail
    _store(run_ctx, {"queued": detail, "channel": ch.get("id"),
                     "type": ch["_type"]})
    return True, detail


def action_notify_status(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Tree action `notify_status`: queue stats -> {notify.stats}."""
    if CTX is None:
        return False, "plugin context is not initialized"
    today = time.strftime("%Y-%m-%d")
    with closing(_db()) as con:
        pending = con.execute(
            "SELECT COUNT(*) c FROM messages WHERE status='pending'").fetchone()["c"]
        failed = con.execute(
            "SELECT COUNT(*) c FROM messages WHERE status='failed'").fetchone()["c"]
        sent_today = con.execute(
            "SELECT COUNT(*) c FROM messages WHERE status='sent' "
            "AND sent_at LIKE ?", [f"{today}%"]).fetchone()["c"]
        last = con.execute("SELECT ts, channel_id, ctype, status, detail "
                           "FROM messages ORDER BY id DESC LIMIT 5").fetchall()
    stats = {
        "pending": pending, "failed": failed, "sent_today": sent_today,
        "channels": [f"{e['_type']}/{e.get('id')}" for e in _channels_all()],
        "recent": [dict(r) for r in last],
    }
    text = (f"notify-hub: pending {pending}, failed {failed}, "
            f"sent today {sent_today}; channels: "
            f"{', '.join(stats['channels']) or 'none'}")
    _store(run_ctx, {"stats": stats, "text": text})
    return True, text
