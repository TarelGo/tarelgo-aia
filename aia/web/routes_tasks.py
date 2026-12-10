"""TarelGo AIA — task trees, bindings, templates: creation and control."""
import json

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import db
from ..engine import runner, tree
from .app import PANEL, audit, form_of, order_sql, render, sort_args
from .deps import template_dependencies

router = APIRouter()

# sort-key -> SQL ORDER BY ('used' = task count, computed in Python)
_TPL_SORT = {
    "name": "name COLLATE NOCASE",
    "created": "created_at {dir}, id {dir}",   # id breaks ties: SQLite seconds are coarse
}


def _safe_tree(form, field="tree"):
    raw = form.get(field, "{}")
    try:
        obj = json.loads(raw or "{}")
        tree.validate(obj)
        return obj, ""
    except (ValueError, tree.TreeError) as exc:
        return None, str(exc)


# ------------------------------------------------------------------ bindings
@router.post("/bindings/save")
async def binding_save(request: Request):
    form = await form_of(request)
    raw_form = getattr(request.state, "form", None) or {}
    days_list = raw_form.getlist("days") if hasattr(raw_form, "getlist") else []
    agent_id = form.get("agent_id", "")
    try:
        ep_id = int(form.get("endpoint_id", "0") or 0)
        rpd = max(1, int(form.get("runs_per_day", "1") or 1))
        jitter = max(0, int(form.get("jitter_min", "30") or 0))
    except ValueError:
        return RedirectResponse(PANEL + f"/agents/{agent_id}?err=Numbers+required", status_code=302)
    if not agent_id or not ep_id:
        return RedirectResponse(PANEL + "/registry?err=Agent+and+connect+required", status_code=302)
    days = ",".join(str(d) for d in days_list) if days_list else form.get("days", "1,2,3,4,5")
    fields = {
        "agent_id": int(agent_id),
        "endpoint_id": ep_id,
        "rights": form.get("rights", "read"),
        "window_start": form.get("window_start", "08:00"),
        "window_end": form.get("window_end", "10:00"),
        "jitter_min": jitter,
        "runs_per_day": rpd,
        "days": days or "1,2,3,4,5",
        "monitor_first": 1 if form.get("monitor_first") else 0,
    }
    bid = form.get("id", "")
    cols = ", ".join(fields)
    ph = ", ".join("?" for _ in fields)
    if bid:
        sets = ", ".join(f"{k}=?" for k in fields)
        db.ex(f"UPDATE bindings SET {sets} WHERE id=?", list(fields.values()) + [bid])
        audit(request, "binding.update", f"#{bid} agent {agent_id}")
        msg = "Schedule updated"
    else:
        db.ex(f"INSERT INTO bindings({cols}) VALUES({ph})", list(fields.values()))
        audit(request, "binding.create", f"agent {agent_id} x endpoint {ep_id}")
        msg = "Binding created — the AIKI now holds this connect"
    return RedirectResponse(PANEL + f"/agents/{agent_id}?msg={msg.replace(' ', '+')}", status_code=302)


@router.post("/bindings/{bid}/delete")
async def binding_delete(request: Request, bid: int):
    b = db.one("SELECT * FROM bindings WHERE id=?", [bid])
    agent_id = b["agent_id"] if b else ""
    tasks = db.one("SELECT COUNT(*) c FROM tasks WHERE binding_id=?", [bid])["c"]
    if tasks:
        return RedirectResponse(
            PANEL + f"/agents/{agent_id}?err=Binding+has+{tasks}+task(s)+-+delete+them+first",
            status_code=302)
    db.ex("DELETE FROM bindings WHERE id=?", [bid])
    audit(request, "binding.delete", f"#{bid}")
    return RedirectResponse(PANEL + f"/agents/{agent_id}?msg=Binding+removed", status_code=302)


# ------------------------------------------------------------------ tasks
@router.post("/tasks/save")
async def task_save(request: Request):
    form = await form_of(request)
    agent_id = form.get("agent_id", "")
    name = (form.get("name") or "").strip()
    if not name or not agent_id:
        return RedirectResponse(PANEL + "/registry?err=Task+name+required", status_code=302)
    obj, err = _safe_tree(form)
    if obj is None:
        return RedirectResponse(
            PANEL + f"/agents/{agent_id}?err=Tree+invalid: {str(err).replace(' ', '+')}", status_code=302)
    template_id = form.get("template_id") or None
    binding_id = form.get("binding_id") or None
    try:
        priority = int(form.get("priority", "0") or 0)
    except ValueError:
        priority = 0
    task_id = form.get("id", "")
    if task_id:
        db.ex("UPDATE tasks SET name=?, binding_id=?, template_id=?, tree=?, priority=? WHERE id=?",
              [name, binding_id, template_id, json.dumps(obj), priority, task_id])
        audit(request, "task.update", f"#{task_id} {name}")
        msg = "Task updated"
    else:
        db.ex("INSERT INTO tasks(agent_id,binding_id,template_id,name,tree,priority) VALUES(?,?,?,?,?,?)",
              [int(agent_id), binding_id, template_id, name, json.dumps(obj), priority])
        audit(request, "task.create", f"agent {agent_id} {name}")
        msg = "Task created"
    return RedirectResponse(PANEL + f"/agents/{agent_id}?msg={msg.replace(' ', '+')}", status_code=302)


@router.post("/tasks/{task_id}/delete")
async def task_delete(request: Request, task_id: int):
    t = db.one("SELECT * FROM tasks WHERE id=?", [task_id])
    db.ex("DELETE FROM tasks WHERE id=?", [task_id])
    audit(request, "task.delete", f"#{task_id}")
    return RedirectResponse(PANEL + f"/agents/{t['agent_id'] if t else ''}?msg=Task+deleted",
                            status_code=302)


@router.post("/tasks/{task_id}/run")
async def task_run(request: Request, task_id: int):
    run_id, msg = runner.execute_task(task_id, mode="run")
    audit(request, "task.run", f"#{task_id} -> {msg[:120]}")
    if run_id:
        return RedirectResponse(PANEL + f"/runs/{run_id}?msg={msg.replace(' ', '+')}", status_code=302)
    return RedirectResponse(PANEL + f"/registry?err={msg.replace(' ', '+')}", status_code=302)


@router.post("/tasks/{task_id}/dry")
async def task_dry(request: Request, task_id: int):
    run_id, msg = runner.execute_task(task_id, mode="dry")
    audit(request, "task.dry", f"#{task_id} -> {msg[:120]}")
    if run_id:
        return RedirectResponse(PANEL + f"/runs/{run_id}?msg=Dry-run+complete", status_code=302)
    return RedirectResponse(PANEL + f"/registry?err={msg.replace(' ', '+')}", status_code=302)


# ------------------------------------------------------------------ templates
@router.get("/templates")
def templates_list(request: Request):
    sort, d = sort_args(request, set(_TPL_SORT) | {"used"}, "created")
    rows = db.q("SELECT * FROM templates")
    deps = {t["id"]: template_dependencies(t["id"]) for t in rows}
    if sort == "used":
        rows = sorted(rows, key=lambda t: len(deps[t["id"]]), reverse=(d == "desc"))
    else:
        rows = db.q("SELECT * FROM templates ORDER BY " + order_sql(_TPL_SORT, sort, d, "created_at DESC, id DESC"))
    return render(request, "templates.html", {"rows": rows, "deps": deps, "sort": sort, "dir": d})


@router.get("/templates/new")
def template_new(request: Request):
    return render(request, "template_form.html", {"t": None, "tree_str": "{\n  \"op\": \"THEN\",\n  \"items\": []\n}"})


@router.get("/templates/{tpl_id}/edit")
def template_edit(request: Request, tpl_id: int):
    t = db.one("SELECT * FROM templates WHERE id=?", [tpl_id])
    if not t:
        return RedirectResponse(PANEL + "/templates", status_code=302)
    import json as _j
    return render(request, "template_form.html", {"t": t, "tree_str": _j.dumps(_j.loads(t["tree"] or "{}"), indent=2)})


@router.post("/templates/save")
async def template_save(request: Request):
    form = await form_of(request)
    name = (form.get("name") or "").strip()
    if not name:
        return RedirectResponse(PANEL + "/templates?err=Name+required", status_code=302)
    obj, err = _safe_tree(form)
    if obj is None:
        return RedirectResponse(
            PANEL + f"/templates?err=Tree+invalid: {str(err).replace(' ', '+')}", status_code=302)
    tpl_id = form.get("id", "")
    if tpl_id:
        db.ex("UPDATE templates SET name=?, description=?, tree=? WHERE id=?",
              [name, form.get("description", ""), json.dumps(obj), tpl_id])
        audit(request, "template.update", f"#{tpl_id} {name}")
        msg = "Template updated"
    else:
        db.ex("INSERT INTO templates(name,description,tree) VALUES(?,?,?)",
              [name, form.get("description", ""), json.dumps(obj)])
        audit(request, "template.create", name)
        msg = "Template created"
    return RedirectResponse(PANEL + f"/templates?msg={msg.replace(' ', '+')}", status_code=302)


@router.post("/templates/{tpl_id}/clone")
async def template_clone(request: Request, tpl_id: int):
    t = db.one("SELECT * FROM templates WHERE id=?", [tpl_id])
    if not t:
        return RedirectResponse(PANEL + "/templates", status_code=302)
    db.ex("INSERT INTO templates(name,description,tree) VALUES(?,?,?)",
          [f"{t['name']} (clone)", t["description"], t["tree"]])
    audit(request, "template.clone", f"#{tpl_id}")
    return RedirectResponse(PANEL + "/templates?msg=Template+cloned", status_code=302)


@router.post("/templates/{tpl_id}/delete")
async def template_delete(request: Request, tpl_id: int):
    from ..engine.cleanup import soft_delete
    soft_delete("templates", tpl_id)
    audit(request, "template.delete", f"#{tpl_id} -> trash")
    return RedirectResponse(PANEL + "/templates?msg=Template+moved+to+trash", status_code=302)


@router.post("/templates/delete-bulk")
async def template_delete_bulk(request: Request):
    """v0.4.0: multi-select delete. Tasks keep their own tree copy, so a
    template deletion never breaks a task — they just lose the link."""
    raw = getattr(request.state, "form", None)
    if raw is None:  # Guard normally parses every panel POST; belt and braces
        raw = await request.form()
    ids = [int(v) for v in raw.getlist("sel") if str(v).isdigit()] if hasattr(raw, "getlist") else []
    from ..engine.cleanup import soft_delete
    n = 0
    for tpl_id in ids:
        if soft_delete("templates", tpl_id):
            n += 1
    audit(request, "template.delete-bulk", f"x{n}")
    return RedirectResponse(PANEL + f"/templates?msg=Moved+{n}+template(s)+to+trash", status_code=302)
