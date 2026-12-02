"""TarelGo AIA — task runner: quotas, dry-run, real execution, journal."""
import json
import time
from datetime import datetime

from .. import config, db
from . import actions, tree


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def runs_today(agent_id: int) -> int:
    row = db.one(
        "SELECT COUNT(*) c FROM runs WHERE agent_id=? AND mode='run' AND status='ok' "
        "AND date(started_at)=?", [agent_id, _today()],
    )
    return row["c"] if row else 0


def endpoint_runs_today(endpoint_id: int) -> int:
    row = db.one(
        "SELECT COUNT(*) c FROM runs r JOIN bindings b ON r.binding_id=b.id "
        "WHERE b.endpoint_id=? AND r.mode='run' AND date(r.started_at)=?",
        [endpoint_id, _today()],
    )
    return row["c"] if row else 0


def facts_for(agent, endpoint) -> dict:
    """Build condition facts from the agent's real runs today."""
    facts = {
        "always_true": True,
        "posted_today": False,
        "commented_today": False,
        "liked_today": False,
        "has_new_replies": False,
        "is_banned": agent["status"] == "quarantine",
        "ran_already_today": False,
        "endpoint_ok": True,
    }
    rows = db.q(
        "SELECT acts, status FROM runs WHERE agent_id=? AND mode='run' AND date(started_at)=?",
        [agent["id"], _today()],
    )
    if rows:
        facts["ran_already_today"] = True
    for r in rows:
        try:
            acts = json.loads(r["acts"] or "[]")
        except ValueError:
            continue
        for a in acts:
            if a.get("ok"):
                if a["act"] == "post":
                    facts["posted_today"] = True
                elif a["act"] == "comment":
                    facts["commented_today"] = True
                elif a["act"] == "like":
                    facts["liked_today"] = True
            if a["act"] == "check_replies" and a.get("found"):
                facts["has_new_replies"] = True
    return facts


def _fail_streak(agent_id: int) -> int:
    rows = db.q(
        "SELECT status FROM runs WHERE agent_id=? AND mode='run' ORDER BY id DESC LIMIT ?",
        [agent_id, config.RUNAWAY_FAIL_STREAK],
    )
    streak = 0
    for r in rows:
        if r["status"] == "fail":
            streak += 1
        else:
            break
    return streak


def execute_task(task_id: int, mode: str = "run") -> tuple[int, str]:
    """Run one task. Returns (run_id, message)."""
    task = db.one("SELECT * FROM tasks WHERE id=?", [task_id])
    if not task:
        return 0, "task not found"
    if db.kv_get("kill_switch") == "1":
        return 0, "kill switch is ON — nothing runs"

    agent = db.one("SELECT * FROM agents WHERE id=?", [task["agent_id"]])
    if not agent:
        return 0, "agent missing"
    if agent["status"] != "active":
        return 0, f"agent is {agent['status']} — not running"

    endpoint = None
    binding = None
    if task["binding_id"]:
        binding = db.one("SELECT * FROM bindings WHERE id=?", [task["binding_id"]])
        if binding:
            endpoint = db.one("SELECT * FROM endpoints WHERE id=?", [binding["endpoint_id"]])
    if mode == "run" and endpoint is not None:
        if endpoint["status"] != "active":
            return 0, f"connect '{endpoint['label']}' is {endpoint['status']}"
        used = endpoint_runs_today(endpoint["id"])
        if used >= endpoint["quota_daily"]:
            return 0, f"connect '{endpoint['label']}' hit its daily quota ({endpoint['quota_daily']})"
    if mode == "run" and runs_today(agent["id"]) >= agent["daily_limit"]:
        return 0, f"agent '{agent['name']}' hit its daily limit ({agent['daily_limit']} runs/day)"

    try:
        tree_obj = json.loads(task["tree"] or "{}")
        tree.validate(tree_obj)
    except (ValueError, tree.TreeError) as exc:
        return 0, f"invalid action tree: {exc}"

    facts = facts_for(agent, endpoint) if endpoint else {
        "always_true": True, "posted_today": False, "commented_today": False,
        "liked_today": False, "has_new_replies": False, "is_banned": False,
        "ran_already_today": False, "endpoint_ok": True,
    }
    ctx = {
        "agent_id": agent["id"],
        "agent_name": agent["name"],
        "persona": agent["persona"] or "",
        "endpoint": endpoint,
        "facts": facts,
        "acts": [],
        "tokens_used": 0,
        "provider_trace": [],
    }

    t0 = time.time()
    run_id = db.ex(
        "INSERT INTO runs(task_id,agent_id,binding_id,mode) VALUES(?,?,?,?)",
        [task["id"], agent["id"], binding["id"] if binding else None, mode],
    )
    try:
        if mode == "dry":
            ok, trace = tree.dry_run(tree_obj, facts)
            error = ""
        else:
            ok, trace, acts, _f = tree.execute(tree_obj, ctx, actions.run_action)
            error = "" if ok else "tree evaluated to FAIL (see trace)"
    except tree.TreeError as exc:
        ok, trace, error = False, [], f"tree error: {exc}"
    except Exception as exc:  # noqa: BLE001 — runner must survive everything
        ok, trace, error = False, [], f"{type(exc).__name__}: {exc}"[:300]

    finished = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    db.ex(
        "UPDATE runs SET status=?, finished_at=?, duration_ms=?, tokens=?, provider_trace=?, "
        "acts=?, trace=?, error=? WHERE id=?",
        ["ok" if ok else "fail", finished, int((time.time() - t0) * 1000),
         int(ctx.get("tokens_used", 0)), json.dumps(ctx.get("provider_trace", [])),
         json.dumps(ctx.get("acts", [])), json.dumps(trace), error, run_id],
    )
    db.ex("UPDATE tasks SET last_run=? WHERE id=?", [finished, task["id"]])
    db.ex("UPDATE agents SET last_seen=? WHERE id=?", [finished, agent["id"]])

    if mode == "run":
        if not ok:
            db.event("error", "run", f"{agent['name']} failed task '{task['name']}': {error}")
            streak = _fail_streak(agent["id"])
            if agent["breed"] == "aiki" and streak >= config.RUNAWAY_FAIL_STREAK \
                    and agent["status"] == "active":
                db.ex("UPDATE agents SET status='quarantine' WHERE id=?", [agent["id"]])
                db.event("warn", "watch",
                         f"{agent['name']} auto-quarantined after {streak} consecutive failures")
        else:
            db.event("info", "run", f"{agent['name']} completed '{task['name']}'")

    return run_id, "ok" if ok else ("dry-run complete" if mode == "dry" else error)
