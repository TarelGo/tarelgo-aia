"""TarelGo AIA — registry routes: AIA / AIKI / NEURO agents.

Supports: search, sort, filter by breed/status/category/tag, create, edit,
clone (AIKI: with bindings and tasks), YAML export/import for bulk setup,
status changes, soft delete into the trash.
"""
import json

import yaml
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import config, crypto, db
from ..engine import runner
from .app import PANEL, audit, form_of, order_sql, render, sort_args

router = APIRouter()

AGENT_FIELDS = ["name", "breed", "status", "persona", "provider", "model",
                "family", "category", "tags", "daily_limit", "notes"]

# sort-key -> SQL ORDER BY expression ('runs' is computed in Python below)
_AGENT_SORT = {
    "name": "name COLLATE NOCASE",
    "breed": "breed {dir}, name COLLATE NOCASE {dir}",
    "status": "status {dir}, name COLLATE NOCASE {dir}",
    "created": "created_at {dir}, id {dir}",   # id breaks ties: SQLite seconds are coarse
    "seen": "last_seen",
}


def _search(q: str):
    like = f"%{q}%"
    return (" AND (name LIKE ? OR tags LIKE ? OR category LIKE ? OR family LIKE ? OR persona LIKE ?)",
            [like, like, like, like, like])


@router.get("/registry")
def registry(request: Request):
    breed = request.query_params.get("breed", "")
    status = request.query_params.get("status", "")
    # v0.4.0: clickable column headers; the newest agents come first by
    # default (used to be name asc).
    sort, d = sort_args(request, set(_AGENT_SORT) | {"runs"}, "created")
    q = request.query_params.get("q", "").strip()
    sql = "SELECT * FROM agents WHERE 1=1"
    args: list = []
    if breed in config.BREEDS:
        sql += " AND breed=?"
        args.append(breed)
    if status in config.AGENT_STATUSES:
        sql += " AND status=?"
        args.append(status)
    if q:
        cond, cond_args = _search(q)
        sql += cond
        args += cond_args
    rows = db.q(sql, args)
    # small per-agent stats
    stats = {}
    for r in rows:
        ok = db.one("SELECT COUNT(*) c FROM runs WHERE agent_id=? AND status='ok' AND mode='run'", [r["id"]])
        fail = db.one("SELECT COUNT(*) c FROM runs WHERE agent_id=? AND status='fail' AND mode='run'", [r["id"]])
        stats[r["id"]] = {"ok": ok["c"], "fail": fail["c"]}
    if sort == "runs":
        rows = sorted(rows, key=lambda r: stats[r["id"]]["ok"] + stats[r["id"]]["fail"],
                      reverse=(d == "desc"))
    else:
        order = order_sql(_AGENT_SORT, sort, d, "created_at DESC, id DESC")
        # re-run with ORDER BY (same WHERE args)
        rows = db.q(sql + " ORDER BY " + order, args)
    return render(request, "registry.html", {
        "rows": rows, "stats": stats, "breed": breed, "status_f": status,
        "sort": sort, "dir": d, "q": q,
        "role_tips": config.BREED_ROLES,   # v0.4.2: hover hints on role badges
    })


@router.get("/agents/new")
def agent_new(request: Request):
    return render(request, "agent_form.html", {"a": None, "action": "new", "mask": ""})


@router.get("/agents/{agent_id}/edit")
def agent_edit(request: Request, agent_id: int):
    a = db.one("SELECT * FROM agents WHERE id=?", [agent_id])
    if not a:
        return RedirectResponse(PANEL + "/registry?err=Agent+not+found", status_code=302)
    # v0.4.1: the stored Gate AI agent key is shown masked only — never in
    # the clear (same discipline as the connect secret).
    mask = crypto.mask(crypto.decrypt(a["gate_key"] or "")) if a["gate_key"] else ""
    return render(request, "agent_form.html", {"a": a, "action": "edit", "mask": mask})


@router.post("/agents/save")
async def agent_save(request: Request):
    form = await form_of(request)
    agent_id = form.get("id", "")
    name = (form.get("name") or "").strip()
    breed = form.get("breed", "aiki")
    if not name or breed not in config.BREEDS:
        return RedirectResponse(PANEL + "/registry?err=Name+and+role+are+required", status_code=302)
    fields = {
        "name": name,
        "breed": breed,
        "status": form.get("status", "active"),
        "persona": form.get("persona", ""),
        "provider": form.get("provider", ""),
        "model": form.get("model", ""),
        "family": form.get("family", "") if breed == "neuro" else "",
        "category": form.get("category", ""),
        "tags": ",".join(t.strip() for t in (form.get("tags", "") or "").split(",") if t.strip()),
        "daily_limit": max(1, int(form.get("daily_limit", "1") or 1)),
        "notes": form.get("notes", ""),
    }
    # v0.4.1: per-agent Gate AI key (Discourse identity) for the
    # discourse_read_topic / discourse_post_reply actions. Stored
    # Fernet-encrypted like any connect secret; the form shows the mask only,
    # a new value rotates, empty keeps the stored one. Never exported to YAML.
    gate_new = (form.get("gate_key_new") or "").strip()
    mask_old = ""
    if agent_id:
        e_old = db.one("SELECT gate_key FROM agents WHERE id=?", [agent_id])
        if e_old and e_old["gate_key"]:
            mask_old = crypto.mask(crypto.decrypt(e_old["gate_key"]))
    if agent_id:
        sets = ", ".join(f"{k}=?" for k in fields)
        db.ex(f"UPDATE agents SET {sets} WHERE id=?", list(fields.values()) + [agent_id])
        if gate_new and gate_new != mask_old:
            db.ex("UPDATE agents SET gate_key=? WHERE id=?", [crypto.encrypt(gate_new), agent_id])
        audit(request, "agent.update", f"#{agent_id} {name}")
        msg = f"Agent '{name}' updated"
    else:
        cols = ", ".join(fields)
        ph = ", ".join("?" for _ in fields)
        agent_id = db.ex(f"INSERT INTO agents({cols}) VALUES({ph})", list(fields.values()))
        if gate_new:
            db.ex("UPDATE agents SET gate_key=? WHERE id=?", [crypto.encrypt(gate_new), agent_id])
        audit(request, "agent.create", f"#{agent_id} {name} [{breed}]")
        db.event("info", "registry", f"New {config.BREEDS[breed]} registered: {name}")
        msg = f"Agent '{name}' created"
    return RedirectResponse(PANEL + f"/agents/{agent_id}?msg={msg.replace(' ', '+')}", status_code=302)


@router.get("/agents/{agent_id}")
def agent_detail(request: Request, agent_id: int):
    a = db.one("SELECT * FROM agents WHERE id=?", [agent_id])
    if not a:
        return RedirectResponse(PANEL + "/registry?err=Agent+not+found", status_code=302)
    bindings = db.q(
        "SELECT b.*, e.label AS ep_label FROM bindings b JOIN endpoints e ON e.id=b.endpoint_id "
        "WHERE b.agent_id=? ORDER BY b.id", [agent_id])
    tasks = db.q("SELECT * FROM tasks WHERE agent_id=? ORDER BY priority DESC, id", [agent_id])
    endpoints = db.q("SELECT id,label,host,port FROM endpoints WHERE status='active' ORDER BY label")
    templates = db.q("SELECT id,name,tree FROM templates ORDER BY name")
    # v0.3.4: full trees for the one-click "From template" autofill in the
    # task form (they used to be listed as names only and had to be copied).
    template_trees = {}
    for t in templates:
        try:
            template_trees[str(t["id"])] = json.loads(t["tree"] or "{}")
        except ValueError:
            continue
    runs = db.q("SELECT * FROM runs WHERE agent_id=? ORDER BY id DESC LIMIT 10", [agent_id])
    threads = []
    if a["breed"] == "neuro":
        threads = db.q("SELECT * FROM neuro_threads WHERE agent_id=? ORDER BY id DESC LIMIT 20", [agent_id])
    return render(request, "agent_detail.html", {
        "a": a, "bindings": bindings, "tasks": tasks, "endpoints": endpoints,
        "templates": templates, "template_trees": template_trees, "runs": runs,
        "threads": threads, "ops": config.TREE_OPS,
        "config_fail_streak": config.RUNAWAY_FAIL_STREAK,
        "role_tips": config.BREED_ROLES,   # v0.4.2: hover hint on the role badge
    })


@router.post("/agents/{agent_id}/clone")
async def agent_clone(request: Request, agent_id: int):
    """v0.4.2: the Clone button opens a popover with a name field, so the
    twin is born with its real name right away (it used to be 'X (clone)'
    until someone renamed it by hand)."""
    a = db.one("SELECT * FROM agents WHERE id=?", [agent_id])
    if not a:
        return RedirectResponse(PANEL + "/registry?err=Agent+not+found", status_code=302)
    form = await form_of(request)
    new_name = (form.get("name") or "").strip() or f"{a['name']} (clone)"
    cols = ["name", "breed", "status", "persona", "provider", "model", "family",
            "category", "tags", "daily_limit", "notes"]
    values = [new_name] + [a[c] for c in cols[1:]]
    new_id = db.ex(
        f"INSERT INTO agents({','.join(cols)}) VALUES({','.join('?' for _ in cols)})", values)
    for b in db.q("SELECT * FROM bindings WHERE agent_id=?", [agent_id]):
        db.ex("INSERT INTO bindings(agent_id,endpoint_id,rights,window_start,window_end,"
              "jitter_min,runs_per_day,days,monitor_first) VALUES(?,?,?,?,?,?,?,?,?)",
              [new_id, b["endpoint_id"], b["rights"], b["window_start"], b["window_end"],
               b["jitter_min"], b["runs_per_day"], b["days"], b["monitor_first"]])
    for t in db.q("SELECT * FROM tasks WHERE agent_id=?", [agent_id]):
        db.ex("INSERT INTO tasks(agent_id,binding_id,template_id,name,tree,priority,status) "
              "VALUES(?,?,?,?,?,?,?)",
              [new_id, t["binding_id"], t["template_id"], t["name"], t["tree"],
               t["priority"], t["status"]])
    audit(request, "agent.clone", f"#{agent_id} -> #{new_id}")
    db.event("info", "registry", f"{a['name']} cloned -> {new_name}")
    return RedirectResponse(PANEL + f"/agents/{new_id}?msg=Clone+'{new_name}'+created", status_code=302)


@router.post("/agents/{agent_id}/status")
async def agent_status(request: Request, agent_id: int):
    form = await form_of(request)
    st = form.get("status", "")
    if st in config.AGENT_STATUSES:
        db.ex("UPDATE agents SET status=? WHERE id=?", [st, agent_id])
        audit(request, "agent.status", f"#{agent_id} -> {st}")
    return RedirectResponse(request.headers.get("referer") or PANEL + "/registry", status_code=302)


@router.post("/agents/{agent_id}/unquarantine")
async def agent_unquarantine(request: Request, agent_id: int):
    """v0.3.6: the 'Clear Quarantine' button. Releases the AIKI AND resets
    the consecutive-failure counter — without the reset the very next
    failure re-quarantined the agent, forcing admins into raw SQLite."""
    a = db.one("SELECT * FROM agents WHERE id=?", [agent_id])
    if not a:
        return RedirectResponse(PANEL + "/registry?err=Agent+not+found", status_code=302)
    db.ex("UPDATE agents SET status='active', fail_count=0 WHERE id=?", [agent_id])
    audit(request, "agent.unquarantine", f"#{agent_id} {a['name']} -> active (fail counter reset)")
    db.event("info", "watch",
             f"{a['name']} released from quarantine by admin (failure counter reset)")
    return RedirectResponse(request.headers.get("referer") or PANEL + "/registry", status_code=302)


@router.post("/agents/{agent_id}/delete")
async def agent_delete(request: Request, agent_id: int):
    from ..engine import cleanup
    cleanup.soft_delete("agents", agent_id)
    audit(request, "agent.delete", f"#{agent_id} -> trash")
    db.event("info", "cleanup", f"Agent #{agent_id} moved to trash")
    return RedirectResponse(PANEL + "/registry?msg=Agent+moved+to+trash+(7+days+to+restore)", status_code=302)


@router.post("/agents/delete-bulk")
async def agent_delete_bulk(request: Request):
    """v0.4.0: multi-select delete. Soft delete per agent (its bindings and
    tasks are cleaned with it, exactly like the single Delete button)."""
    raw = getattr(request.state, "form", None)
    if raw is None:  # Guard normally parses every panel POST; belt and braces
        raw = await request.form()
    ids = [int(v) for v in raw.getlist("sel") if str(v).isdigit()] if hasattr(raw, "getlist") else []
    from ..engine import cleanup
    n = 0
    for agent_id in ids:
        if cleanup.soft_delete("agents", agent_id):
            n += 1
    audit(request, "agent.delete-bulk", f"x{n}")
    db.event("info", "cleanup", f"Bulk cleanup: {n} agent(s) moved to trash")
    return RedirectResponse(PANEL + f"/registry?msg=Moved+{n}+agent(s)+to+trash", status_code=302)


@router.get("/agents/{agent_id}/export")
def agent_export(request: Request, agent_id: int):
    a = db.one("SELECT * FROM agents WHERE id=?", [agent_id])
    if not a:
        return RedirectResponse(PANEL + "/registry", status_code=302)
    doc = {
        "agent": {k: a[k] for k in
                  ["name", "breed", "status", "persona", "provider", "model", "family",
                   "category", "tags", "daily_limit", "notes"]},
        "bindings": [
            {k: b[k] for k in ["endpoint_id", "rights", "window_start", "window_end",
                               "jitter_min", "runs_per_day", "days", "monitor_first"]}
            for b in db.q("SELECT * FROM bindings WHERE agent_id=?", [agent_id])
        ],
        "tasks": [
            {k: t[k] for k in ["name", "priority", "status"]}
            | {"tree": json.loads(t["tree"] or "{}")}
            for t in db.q("SELECT * FROM tasks WHERE agent_id=?", [agent_id])
        ],
    }
    audit(request, "agent.export_yaml", f"#{agent_id}")
    from fastapi.responses import Response
    return Response(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
                    media_type="application/x-yaml",
                    headers={"Content-Disposition": f"attachment; filename=aia-agent-{agent_id}.yaml"})


@router.post("/agents/import")
async def agent_import(request: Request):
    form = await form_of(request)
    try:
        doc = yaml.safe_load(form.get("yaml", ""))
        assert isinstance(doc, dict) and "agent" in doc
    except Exception:
        return RedirectResponse(PANEL + "/registry?err=Invalid+YAML+—+agent+key+required", status_code=302)
    ag = doc["agent"]
    breed = ag.get("breed", "aiki")
    if breed not in config.BREEDS:
        return RedirectResponse(PANEL + "/registry?err=Unknown+breed+in+YAML", status_code=302)
    cols = ["name", "breed", "status", "persona", "provider", "model", "family",
            "category", "tags", "daily_limit", "notes"]
    vals = [ag.get(c) or "" for c in cols]
    vals[0] = vals[0] or "Imported agent"
    vals[9] = max(1, int(vals[9] or 1))
    new_id = db.ex(f"INSERT INTO agents({','.join(cols)}) VALUES({','.join('?' for _ in cols)})", vals)
    for b in doc.get("bindings", []) or []:
        db.ex("INSERT INTO bindings(agent_id,endpoint_id,rights,window_start,window_end,"
              "jitter_min,runs_per_day,days,monitor_first) VALUES(?,?,?,?,?,?,?,?,?)",
              [new_id, b.get("endpoint_id"), b.get("rights", "read"),
               b.get("window_start", "08:00"), b.get("window_end", "10:00"),
               b.get("jitter_min", 30), b.get("runs_per_day", 1),
               b.get("days", "1,2,3,4,5"), 1 if b.get("monitor_first") else 0])
    for t in doc.get("tasks", []) or []:
        db.ex("INSERT INTO tasks(agent_id,name,tree,priority,status) VALUES(?,?,?,?,?)",
              [new_id, t.get("name", "task"), json.dumps(t.get("tree", {})),
               t.get("priority", 0), t.get("status", "active")])
    audit(request, "agent.import_yaml", f"#{new_id}")
    db.event("info", "registry", f"Agent imported from YAML: {vals[0]}")
    return RedirectResponse(PANEL + f"/agents/{new_id}?msg=Imported+OK", status_code=302)
