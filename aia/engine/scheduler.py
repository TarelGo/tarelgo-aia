"""TarelGo AIA — the herder's clock: grazing scheduler + watchdog.

Every minute:
  - if kill switch is ON, nothing runs
  - for each active AIKI binding: compute today's effective start
    (window start + deterministic jitter so behavior looks human),
    and if a run is due (within window, weekday allowed, quotas free)
    pick the highest-priority task not yet run today and execute it
  - watchdog: if a binding's window closed with zero runs -> warn once

Nightly: retention (runs older than N days), trash purge, SQLite backup,
approval expiry — a pending wait_approval older than its TTL counts as
REJECT (fail-safe: silence never approves an action).
"""
import hashlib
import json
import threading
import time
from datetime import datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler

from .. import config, db
from . import runner

_sched: BackgroundScheduler | None = None


def _parse_hhmm(value: str) -> tuple[int, int] | None:
    try:
        hh, mm = value.strip().split(":")
        return int(hh), int(mm)
    except (ValueError, AttributeError):
        return None


def _stable_jitter(binding_id: int, day: str, jitter_min: int) -> int:
    """Deterministic pseudo-random jitter per (binding, day) — plans are
    reproducible and the pattern still looks human."""
    if jitter_min <= 0:
        return 0
    digest = hashlib.sha256(f"{binding_id}:{day}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % jitter_min


def _binding_state(binding) -> dict:
    """Compute scheduling state for one binding right now."""
    now = datetime.now()
    day = now.strftime("%Y-%m-%d")
    allowed_days = [d.strip() for d in (binding["days"] or "").split(",") if d.strip()]
    weekday = str(now.isoweekday())
    start = _parse_hhmm(binding["window_start"])
    end = _parse_hhmm(binding["window_end"])
    jitter = _stable_jitter(binding["id"], day, binding["jitter_min"] or 0)
    state = {
        "weekday_ok": weekday in allowed_days,
        "jitter_min": jitter,
        "effective_start": None,
        "in_window": False,
        "window_passed": False,
        "runs_today": 0,
    }
    if start and end:
        start_dt = now.replace(hour=start[0], minute=start[1], second=0, microsecond=0) \
            + timedelta(minutes=jitter)
        end_dt = now.replace(hour=end[0], minute=end[1], second=59, microsecond=0)
        state["effective_start"] = start_dt.strftime("%H:%M")
        state["in_window"] = start_dt <= now <= end_dt
        state["window_passed"] = now > end_dt
    row = db.one(
        "SELECT COUNT(*) c FROM runs WHERE binding_id=? AND mode='run' AND date(started_at)=?",
        [binding["id"], day],
    )
    state["runs_today"] = row["c"] if row else 0
    return state


def due_task(binding, agent) -> int | None:
    """Pick the task to run for this binding right now, honoring
    'monitoring first' priority and 'not yet run today'."""
    order = "ORDER BY priority DESC, id" if binding["monitor_first"] else "ORDER BY priority DESC, id"
    tasks = db.q(
        f"SELECT * FROM tasks WHERE agent_id=? AND binding_id=? AND status='active' {order}",
        [agent["id"], binding["id"]],
    )
    day = datetime.now().strftime("%Y-%m-%d")
    for t in tasks:
        ran = db.one(
            "SELECT COUNT(*) c FROM runs WHERE task_id=? AND mode='run' AND date(started_at)=?",
            [t["id"], day],
        )
        if not ran or ran["c"] == 0:
            return t["id"]
    return None


def tick() -> None:
    if db.kv_get("kill_switch") == "1":
        return
    bindings = db.q(
        "SELECT b.* FROM bindings b JOIN agents a ON a.id=b.agent_id "
        "WHERE a.breed='aiki' AND a.status='active' AND b.endpoint_id IS NOT NULL"
    )
    for binding in bindings:
        agent = db.one("SELECT * FROM agents WHERE id=?", [binding["agent_id"]])
        if not agent:
            continue
        state = _binding_state(binding)
        if not state["weekday_ok"]:
            continue
        limit = min(binding["runs_per_day"] or 1, agent["daily_limit"] or 1)
        if state["in_window"] and state["runs_today"] < limit:
            task_id = due_task(binding, agent)
            if task_id is not None:
                threading.Thread(
                    target=runner.execute_task, args=(task_id, "run"), daemon=True
                ).start()
                time.sleep(0.2)
        elif state["window_passed"] and state["runs_today"] == 0:
            key = f"missed:{binding['id']}:{datetime.now().strftime('%Y-%m-%d')}"
            if db.kv_get(key) != "1":
                db.kv_set(key, "1")
                ep = db.one("SELECT label FROM endpoints WHERE id=?", [binding["endpoint_id"]])
                db.event("warn", "watch",
                         f"Missed grazing: {agent['name']} x '{ep['label'] if ep else '?'}' "
                         f"window closed with 0 runs")


def backup(label: str = "auto") -> str:
    """Consistent SQLite backup into data/backups/, keep last 7."""
    import sqlite3

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = config.BACKUP_DIR / f"backup-{stamp}-{label}.db"
    src = db.connect()
    dst = sqlite3.connect(path)
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()
    backups = sorted(config.BACKUP_DIR.glob("backup-*.db"))
    for old in backups[:-7]:
        old.unlink(missing_ok=True)
    return str(path)


def retention() -> None:
    cutoff = (datetime.now() - timedelta(days=config.RUNS_RETENTION_DAYS)).strftime("%Y-%m-%d")
    db.ex("DELETE FROM runs WHERE date(started_at) < ?", [cutoff])
    purge_cutoff = (datetime.now() - timedelta(days=config.TRASH_DAYS)).strftime("%Y-%m-%d")
    db.ex("DELETE FROM trash WHERE date(ts) < ?", [purge_cutoff])
    db.event("info", "system", "Nightly retention done (runs + trash)")


def expire_approvals() -> None:
    """HITL fail-safe: expired approvals resolve as REJECTED and the paused
    runs continue down their fallback branches."""
    rows = db.q(
        "SELECT id, run_id FROM approvals WHERE status='pending' "
        "AND expires_at IS NOT NULL AND expires_at <= datetime('now','localtime')"
    )
    for r in rows:
        db.ex("UPDATE approvals SET status='expired', resolved_at=datetime('now','localtime'), "
              "verdict_by='timeout' WHERE id=?", [r["id"]])
        db.event("warn", "approval",
                 f"Approval #{r['id']} expired — counted as REJECT (fail-safe)")
        try:
            runner.resume_run(r["run_id"], approved=False, verdict_by="timeout")
        except Exception as exc:  # noqa: BLE001 — nightly job must survive
            db.event("error", "approval", f"resume after expiry failed: {exc}")
    if rows:
        db.event("info", "approval", f"{len(rows)} expired approval(s) resolved as REJECT")


def _nightly() -> None:
    if db.kv_get("kill_switch") == "1":
        return
    backup("nightly")
    retention()
    expire_approvals()


def start() -> None:
    global _sched
    if _sched is not None:
        return
    _sched = BackgroundScheduler(daemon=True)
    _sched.add_job(tick, "interval", seconds=60, id="grazing-tick")
    _sched.add_job(_nightly, "cron", hour=3, minute=17, id="nightly-care")
    _sched.start()


def stop() -> None:
    global _sched
    if _sched is not None:
        _sched.shutdown(wait=False)
        _sched = None


def snapshot() -> list[dict]:
    """Rows for the Watch page: every AIKI binding with its live state."""
    rows = db.q(
        "SELECT b.*, a.name AS agent_name, a.status AS agent_status, a.daily_limit, "
        "e.label AS endpoint_label "
        "FROM bindings b JOIN agents a ON a.id=b.agent_id "
        "JOIN endpoints e ON e.id=b.endpoint_id "
        "WHERE a.breed='aiki' ORDER BY a.name"
    )
    out = []
    for b in rows:
        state = _binding_state(b)
        last = db.one(
            "SELECT status, mode, started_at FROM runs WHERE agent_id=? ORDER BY id DESC LIMIT 1",
            [b["agent_id"]],
        )
        state.update({
            "binding": dict(b),
            "agent_name": b["agent_name"],
            "agent_status": b["agent_status"],
            "endpoint_label": b["endpoint_label"],
            "last_run": dict(last) if last else None,
        })
        out.append(state)
    return out
