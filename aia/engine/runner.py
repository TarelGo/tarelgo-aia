"""TarelGo AIA — task runner: quotas, dry-run, real execution, journal.

v0.3.0: runs can PAUSE on wait_approval (HITL). The interpreter stack is
serialized into runs.state, the run status becomes 'waiting', and a human
verdict (approve/reject) resumes the tree exactly where it stopped.
Fail-safe: a pending approval that expires is treated as REJECT.
"""
import json
import threading
import time
from datetime import datetime

from .. import config, db
from . import actions, tree

# One verdict at a time, process-wide: two simultaneous resumes of the same
# run (admin double-click, Telegram AND Discord transport) must never both
# execute the tree — side-effectful actions would run twice.
_RESUME_LOCK = threading.Lock()


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def runs_today(agent_id: int) -> int:
    row = db.one(
        "SELECT COUNT(*) c FROM runs WHERE agent_id=? AND mode='run' AND status IN ('ok','waiting') "
        "AND date(started_at)=?", [agent_id, _today()],
    )
    return row["c"] if row else 0


def endpoint_runs_today(endpoint_id: int) -> int:
    row = db.one(
        "SELECT COUNT(*) c FROM runs r JOIN bindings b ON r.binding_id=b.id "
        "WHERE b.endpoint_id=? AND r.mode='run' AND status IN ('ok','waiting') AND date(r.started_at)=?",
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
                # v0.4.1: discourse_post_reply is a first-class publish —
                # the "1 human action per day" guards must see it too.
                if a["act"] in ("post", "discourse_post_reply"):
                    facts["posted_today"] = True
                elif a["act"] == "comment":
                    facts["commented_today"] = True
                elif a["act"] == "like":
                    facts["liked_today"] = True
            if a["act"] == "check_replies" and a.get("found"):
                facts["has_new_replies"] = True
    return facts


def auto_quarantine_enabled() -> bool:
    """v0.3.6: the env switch (AIA_AUTO_QUARANTINE=0) hard-disables the
    mechanism; the Settings toggle (kv auto_quarantine) does the same at
    runtime, without a restart. Default: ON."""
    return config.AUTO_QUARANTINE and db.kv_get("auto_quarantine") != "0"


def bump_fail(agent_id: int) -> int:
    """v0.3.6: persistent consecutive-failure counter. Replaces the old
    run-history heuristic, which made quarantine sticky: clearing the status
    did NOT reset the counter, so the very next failure re-quarantined the
    AIKI. Reset paths: any successful run, and the Clear Quarantine button."""
    db.ex("UPDATE agents SET fail_count=COALESCE(fail_count,0)+1 WHERE id=?", [agent_id])
    row = db.one("SELECT fail_count c FROM agents WHERE id=?", [agent_id])
    return row["c"] if row else 0


def _load_context(run_row, task, agent) -> dict:
    """Rebuild the execution context, preferring the saved state (post-pause)
    so facts, drafted text and LLM output survive the pause."""
    endpoint = None
    binding = None
    if task["binding_id"]:
        binding = db.one("SELECT * FROM bindings WHERE id=?", [task["binding_id"]])
        if binding:
            endpoint = db.one("SELECT * FROM endpoints WHERE id=?", [binding["endpoint_id"]])
    try:
        saved = json.loads(run_row["state"] or "{}")
    except ValueError:
        saved = {}
    saved_ctx = saved.get("ctx") or {}
    ctx = {
        "agent_id": agent["id"],
        "agent_name": agent["name"],
        "persona": agent["persona"] or "",
        "endpoint": endpoint,
        "facts": saved_ctx.get("facts") or {},
        "acts": saved_ctx.get("acts") or [],
        "tokens_used": int(saved_ctx.get("tokens_used") or 0),
        "provider_trace": saved_ctx.get("provider_trace") or [],
        "llm_output": saved_ctx.get("llm_output") or "",
        "read_text": saved_ctx.get("read_text") or "",
        "vars": saved_ctx.get("vars") or {},   # v0.3.4: stored variables survive pauses
        "run_id": run_row["id"],
        "task_id": task["id"],
    }
    return ctx


def _first_fail_detail(trace, depth: int = 0) -> str:
    """v0.4.2: dig the FIRST failing action's detail out of the tree trace
    (watchdog abandons, refused publishes, rate limits...). The generic
    'tree evaluated to FAIL' used to hide exactly the string the admin
    needed in the journal and the Telegram failure event."""
    if depth > 8:
        return ""
    if isinstance(trace, list):
        for item in trace:
            found = _first_fail_detail(item, depth + 1)
            if found:
                return found
        return ""
    if not isinstance(trace, dict):
        return ""
    if trace.get("ok") is False and trace.get("detail"):
        return str(trace["detail"])[:200]
    for item in trace.get("items", []) or []:
        found = _first_fail_detail(item, depth + 1)
        if found:
            return found
    return ""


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
        "llm_output": "",
        "read_text": "",
        "vars": {},   # v0.3.4: {store}d variables, template lookup namespace
    }

    t0 = time.time()
    run_id = db.ex(
        "INSERT INTO runs(task_id,agent_id,binding_id,mode) VALUES(?,?,?,?)",
        [task["id"], agent["id"], binding["id"] if binding else None, mode],
    )
    ctx["run_id"] = run_id
    ctx["task_id"] = task["id"]

    status = "done"
    ok = False
    trace: dict | list = []
    state: dict | None = None
    error = ""
    try:
        if mode == "dry":
            ok, trace = tree.dry_run(tree_obj, facts)
        else:
            status, ok, trace, state = tree.execute(tree_obj, ctx, actions.run_action)
            if status == "done":
                error = "" if ok else _fail_error(trace)
    except tree.TreeError as exc:
        status, ok, trace, error = "done", False, [], f"tree error: {exc}"
    except Exception as exc:  # noqa: BLE001 — runner must survive everything
        status, ok, trace, error = "done", False, [], f"{type(exc).__name__}: {exc}"[:300]

    finished = _now()
    if status == "paused":
        # HITL pause: keep the run open, store the interpreter stack.
        approval_id = (state or {}).get("approval_id")
        db.ex(
            "UPDATE runs SET status='waiting', tokens=?, provider_trace=?, acts=?, "
            "trace=?, error=?, state=? WHERE id=?",
            [int(ctx.get("tokens_used", 0)), json.dumps(ctx.get("provider_trace", [])),
             json.dumps(ctx.get("acts", [])), json.dumps(trace), "",
             json.dumps({"frames": (state or {}).get("frames", []),
                         "ctx": {k: ctx.get(k) for k in
                                 ("facts", "acts", "tokens_used", "provider_trace",
                                  "llm_output", "read_text", "vars")}}),
             run_id],
        )
        db.ex("UPDATE tasks SET last_run=? WHERE id=?", [finished, task["id"]])
        ap = db.one("SELECT prompt FROM approvals WHERE id=?", [approval_id]) if approval_id else None
        db.event("warn", "approval",
                 f"{agent['name']} waits for a human verdict on run #{run_id}"
                 + (f": {ap['prompt'][:120]}" if ap else ""))
        return run_id, f"waiting for approval #{approval_id}"

    db.ex(
        "UPDATE runs SET status=?, finished_at=?, duration_ms=?, tokens=?, provider_trace=?, "
        "acts=?, trace=?, error=?, state='' WHERE id=?",
        ["ok" if ok else "fail", finished, int((time.time() - t0) * 1000),
         int(ctx.get("tokens_used", 0)), json.dumps(ctx.get("provider_trace", [])),
         json.dumps(ctx.get("acts", [])), json.dumps(trace), error, run_id],
    )
    db.ex("UPDATE tasks SET last_run=? WHERE id=?", [finished, task["id"]])
    db.ex("UPDATE agents SET last_seen=? WHERE id=?", [finished, agent["id"]])

    if mode == "run":
        if not ok:
            db.event("error", "run", f"{agent['name']} failed task '{task['name']}': {error}")
            streak = bump_fail(agent["id"])
            if auto_quarantine_enabled() and agent["breed"] == "aiki" \
                    and streak >= config.RUNAWAY_FAIL_STREAK and agent["status"] == "active":
                db.ex("UPDATE agents SET status='quarantine' WHERE id=?", [agent["id"]])
                db.event("warn", "watch",
                         f"{agent['name']} auto-quarantined after {streak} consecutive failures "
                         f"(clear it in Registry)")
        else:
            db.ex("UPDATE agents SET fail_count=0 WHERE id=?", [agent["id"]])
            db.event("info", "run", f"{agent['name']} completed '{task['name']}'")

    return run_id, ("dry-run complete" if mode == "dry" else "ok") if ok else error


def _fail_error(trace) -> str:
    """FAIL error string: generic prefix + the first failing action's own
    detail (v0.4.2) when there is one."""
    base = "tree evaluated to FAIL (see trace)"
    detail = _first_fail_detail(trace)
    return f"{base} — {detail}" if detail else base


def resume_run(run_id: int, approved: bool, verdict_by: str = "",
               approval_id: int | None = None) -> tuple[bool, str]:
    """Apply a human verdict to a waiting run and continue the tree.
    Returns (resumed, detail): resumed=False only when the verdict could NOT
    be applied (wrong state, kill switch, corrupt data). When resumed=True
    the tree continued — detail says whether it finished ok, failed, or
    paused again on the next HITL node.

    approval_id targets the verdict at ONE pending approval. Transport
    plugins must pass it: a stale verdict for an already-resolved approval
    then refuses cleanly instead of leaking onto the run's NEXT pending
    approval. Admin UI / expiry path may omit it (applies to the oldest
    pending approval of the run, preserving the v0.3.0 behavior)."""
    with _RESUME_LOCK:
        return _resume_run_locked(run_id, approved, verdict_by, approval_id)


def _resume_run_locked(run_id: int, approved: bool, verdict_by: str,
                       approval_id: int | None) -> tuple[bool, str]:
    run = db.one("SELECT * FROM runs WHERE id=?", [run_id])
    if not run:
        return False, "run not found"
    if run["status"] != "waiting":
        return False, f"run #{run_id} is {run['status']}, not waiting"
    if db.kv_get("kill_switch") == "1":
        return False, "kill switch is ON — verdict NOT applied, run stays paused"

    task = db.one("SELECT * FROM tasks WHERE id=?", [run["task_id"]])
    agent = db.one("SELECT * FROM agents WHERE id=?", [run["agent_id"]]) if run["agent_id"] else None
    if not task or not agent:
        db.ex("UPDATE runs SET status='fail', finished_at=?, error=? WHERE id=?",
              [_now(), "task or agent vanished while waiting", run_id])
        return False, "task or agent missing"

    try:
        saved = json.loads(run["state"] or "{}")
    except ValueError:
        return False, "saved state is corrupt"
    frames = saved.get("frames") or []
    if not frames or not frames[-1].get("paused"):
        return False, "no pause point in saved state"

    # The kernel owns the approval state: whoever calls resume (admin UI,
    # transport plugin, CLI) gets a consistent verdict record. Targeted
    # mode (approval_id) refuses stale verdicts instead of mis-applying.
    pending = db.one("SELECT id FROM approvals WHERE run_id=? AND status='pending' "
                     "ORDER BY id LIMIT 1", [run_id])
    if approval_id is not None:
        if not pending or int(pending["id"]) != int(approval_id):
            return False, f"approval #{approval_id} already resolved (stale verdict ignored)"
        target_id = pending["id"]
    else:
        target_id = pending["id"] if pending else None
    db.ex("UPDATE approvals SET status=?, verdict_by=?, resolved_at=datetime('now','localtime') "
          "WHERE id=?",
          ["approved" if approved else "rejected", verdict_by or "admin", target_id])

    ctx = _load_context(run, task, agent)
    frames[-1]["verdict"] = bool(approved)
    frames[-1]["verdict_detail"] = (
        f"{'approved' if approved else 'rejected'} by {verdict_by or 'admin'}")

    try:
        tree_obj = json.loads(task["tree"] or "{}")
    except ValueError:
        return False, "task tree is corrupt"

    status, ok, trace, state = "done", False, [], None
    try:
        tree.validate(tree_obj)
        status, ok, trace, state = tree.execute(tree_obj, ctx, actions.run_action,
                                                state={"frames": frames})
    except tree.TreeError as exc:
        status, ok, trace = "done", False, {"error": f"tree error: {exc}"}
    except Exception as exc:  # noqa: BLE001
        status, ok, trace = "done", False, {"error": f"{type(exc).__name__}: {exc}"[:300]}

    if status == "paused":
        # the tree paused again on a further wait_approval — stay waiting
        db.ex(
            "UPDATE runs SET status='waiting', tokens=?, provider_trace=?, acts=?, trace=?, "
            "state=? WHERE id=?",
            [int(ctx.get("tokens_used", 0)), json.dumps(ctx.get("provider_trace", [])),
             json.dumps(ctx.get("acts", [])), json.dumps(trace),
             json.dumps({"frames": (state or {}).get("frames", []),
                         "ctx": {k: ctx.get(k) for k in
                                 ("facts", "acts", "tokens_used", "provider_trace",
                                  "llm_output", "read_text", "vars")}}),
             run_id],
        )
        db.event("warn", "approval",
                 f"{agent['name']} waits again on run #{run_id} (next HITL node)")
        return True, "paused again — awaiting the next verdict"
    duration_ms = 0
    try:
        started = datetime.strptime(run["started_at"], "%Y-%m-%d %H:%M:%S")
        duration_ms = int((datetime.now() - started).total_seconds() * 1000)
    except ValueError:
        pass
    error = "" if ok else _fail_error(trace)
    db.ex(
        "UPDATE runs SET status=?, finished_at=?, duration_ms=?, tokens=?, provider_trace=?, "
        "acts=?, trace=?, error=?, state='' WHERE id=?",
        ["ok" if ok else "fail", _now(), duration_ms,
         int(ctx.get("tokens_used", 0)), json.dumps(ctx.get("provider_trace", [])),
         json.dumps(ctx.get("acts", [])), json.dumps(trace), error, run_id],
    )
    db.ex("UPDATE agents SET last_seen=? WHERE id=?", [_now(), agent["id"]])
    db.event("info" if ok else "error", "run",
             f"{agent['name']} resumed run #{run_id}: {'ok' if ok else 'fail'} "
             f"({verdict_by or 'admin'})")
    return True, f"resumed: {'ok' if ok else 'fail'}"
