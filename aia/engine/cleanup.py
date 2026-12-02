"""TarelGo AIA — cleanup engine: soft delete (trash), purges, retention.

Safety rails (frozen v0.2.0):
  - entities go to trash first (7 days), restore anytime
  - hard purge requires explicit confirmation in the UI
  - a SQLite backup is taken automatically before any mass deletion
  - audit_log is never auto-deleted
"""
import json
from datetime import datetime, timedelta

from .. import config, db

ENTITY_TABLES = {
    "agents": "agents",
    "endpoints": "endpoints",
    "templates": "templates",
    "tasks": "tasks",
    "bindings": "bindings",
    "runs": "runs",
    "events": "events",
    "threads": "neuro_threads",
    "orders": "orders",
}

# entities that go through the trash (have references or value)
SOFT_ENTITIES = {"agents", "endpoints", "templates", "tasks"}
# entities that are cleaned directly (logs)
HARD_ENTITIES = {"runs", "events", "threads", "orders", "bindings"}


def soft_delete(entity: str, entity_id: int) -> bool:
    table = ENTITY_TABLES.get(entity)
    if not table or entity not in SOFT_ENTITIES:
        return False
    row = db.one(f"SELECT * FROM {table} WHERE id=?", [entity_id])
    if not row:
        return False
    purge_after = (datetime.now() + timedelta(days=config.TRASH_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    db.ex("INSERT INTO trash(entity,entity_id,payload,purged_after) VALUES(?,?,?,?)",
          [entity, entity_id, json.dumps(dict(row), default=str), purge_after])
    if entity == "agents":
        db.ex("DELETE FROM tasks WHERE agent_id=?", [entity_id])
        db.ex("DELETE FROM bindings WHERE agent_id=?", [entity_id])
    db.ex(f"DELETE FROM {table} WHERE id=?", [entity_id])
    return True


def restore(trash_id: int) -> bool:
    row = db.one("SELECT * FROM trash WHERE id=?", [trash_id])
    if not row:
        return False
    table = ENTITY_TABLES.get(row["entity"])
    if not table:
        return False
    payload = json.loads(row["payload"])
    cols = list(payload.keys())
    vals = [payload[c] for c in cols]
    db.ex(f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' for _ in cols)}) "
          f"ON CONFLICT(id) DO UPDATE SET {','.join(f'{c}=excluded.{c}' for c in cols)}", vals)
    db.ex("DELETE FROM trash WHERE id=?", [trash_id])
    return True


def purge_trash_item(trash_id: int) -> None:
    db.ex("DELETE FROM trash WHERE id=?", [trash_id])


def purge_trash_all() -> int:
    n = db.one("SELECT COUNT(*) c FROM trash")["c"]
    db.ex("DELETE FROM trash")
    return n


def preview(entity: str, filters: dict) -> int:
    """Count rows that would be deleted — shown BEFORE any deletion."""
    if entity not in ENTITY_TABLES:
        return 0
    if entity == "agents" and filters.get("runaways"):
        rows = db.q("SELECT id FROM agents WHERE breed='aiki'")
        from . import scheduler as sch
        from .runner import _fail_streak
        count = 0
        for r in rows:
            if _fail_streak(r["id"]) >= config.RUNAWAY_FAIL_STREAK:
                count += 1
                continue
            a = db.one("SELECT status,last_seen FROM agents WHERE id=?", [r["id"]])
            if a and a["status"] == "active":
                if not a["last_seen"]:
                    count += 1
                else:
                    try:
                        seen = datetime.fromisoformat(a["last_seen"])
                        if datetime.now() - seen > timedelta(hours=int(filters.get("silent_hours", 24))):
                            count += 1
                    except ValueError:
                        pass
        return count
    where = ["1=1"]
    args: list = []
    if filters.get("status") in config.AGENT_STATUSES:
        where.append("status=?")
        args.append(filters["status"])
    if filters.get("breed") in config.BREEDS:
        where.append("breed=?")
        args.append(filters["breed"])
    if filters.get("older_than"):
        try:
            days = int(filters["older_than"])
            cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
            date_col = "date(started_at)" if entity == "runs" else "date(created_at)"
            where.append(f"{date_col} < ?")
            args.append(cutoff)
        except ValueError:
            pass
    row = db.one(f"SELECT COUNT(*) c FROM {ENTITY_TABLES[entity]} WHERE {' AND '.join(where)}", args)
    return row["c"] if row else 0


def hard_delete(entity: str, filters: dict, runaways: bool = False) -> int:
    """Mass deletion WITHOUT trash (UI asks to type DELETE). Auto-backup first."""
    from . import scheduler as sch
    sch.backup("pre-mass-delete")
    if entity == "agents" and runaways:
        rows = db.q("SELECT id FROM agents WHERE breed='aiki'")
        victims: list[int] = []
        from .runner import _fail_streak
        for r in rows:
            if _fail_streak(r["id"]) >= config.RUNAWAY_FAIL_STREAK:
                victims.append(r["id"])
                continue
            a = db.one("SELECT status,last_seen FROM agents WHERE id=?", [r["id"]])
            if a and a["status"] == "active":
                if not a["last_seen"]:
                    victims.append(r["id"])
                else:
                    try:
                        seen = datetime.fromisoformat(a["last_seen"])
                        if datetime.now() - seen > timedelta(hours=int(filters.get("silent_hours", 24))):
                            victims.append(r["id"])
                    except ValueError:
                        pass
        for aid in victims:
            soft_delete("agents", aid)
        return len(victims)
    table = ENTITY_TABLES.get(entity)
    if not table:
        return 0
    where = ["1=1"]
    args: list = []
    if entity == "agents" and filters.get("status") in config.AGENT_STATUSES:
        where.append("status=?")
        args.append(filters["status"])
    if entity == "agents" and filters.get("breed") in config.BREEDS:
        where.append("breed=?")
        args.append(filters["breed"])
    if filters.get("older_than"):
        try:
            days = int(filters["older_than"])
            cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
            date_col = "date(started_at)" if entity == "runs" else "date(created_at)"
            where.append(f"{date_col} < ?")
            args.append(cutoff)
        except ValueError:
            pass
    row = db.one(f"SELECT COUNT(*) c FROM {table} WHERE {' AND '.join(where)}", args)
    count = row["c"] if row else 0
    db.ex(f"DELETE FROM {table} WHERE {' AND '.join(where)}", args)
    return count
