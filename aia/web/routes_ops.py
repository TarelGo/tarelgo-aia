"""TarelGo AIA — operations: dashboard, watch, journal, events, kill switch,
cleanup/trash, settings (TOTP, backups), order box for the master AIA."""
import json

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import config, crypto, db, security
from ..engine import cleanup, providers, runner, scheduler
from .app import PANEL, audit, form_of, order_sql, render, sort_args

router = APIRouter()

# sort-key -> SQL ORDER BY fragment (whitelisted, v0.4.0)
_RUN_SORT = {
    "id": "r.id",
    "started": "r.started_at {dir}, r.id {dir}",
    "agent": "a.name COLLATE NOCASE {dir}, r.id {dir}",
    "task": "t.name COLLATE NOCASE {dir}, r.id {dir}",
    "status": "r.status {dir}, r.id {dir}",
    "tokens": "r.tokens {dir}, r.id {dir}",
    "duration": "r.duration_ms {dir}, r.id {dir}",
}
_EVENT_SORT = {
    "ts": "id",
    "level": "level {dir}, id {dir}",
    "kind": "kind {dir}, id {dir}",
}


@router.get("/dashboard")
def dashboard(request: Request):
    counts = {
        "aia": db.one("SELECT COUNT(*) c FROM agents WHERE breed='aia'")["c"],
        "aiki": db.one("SELECT COUNT(*) c FROM agents WHERE breed='aiki' AND status='active'")["c"],
        "neuro": db.one("SELECT COUNT(*) c FROM agents WHERE breed='neuro' AND status='active'")["c"],
    }
    runs24 = db.q(
        "SELECT status, COUNT(*) c FROM runs WHERE mode='run' AND started_at >= datetime('now','localtime','-1 day') GROUP BY status")
    ok24 = sum(r["c"] for r in runs24 if r["status"] == "ok")
    fail24 = sum(r["c"] for r in runs24 if r["status"] == "fail")
    tokens7 = db.one(
        "SELECT COALESCE(SUM(tokens),0) t FROM runs WHERE started_at >= datetime('now','localtime','-7 day')")["t"]
    recent = db.q(
        "SELECT r.*, a.name AS agent_name FROM runs r JOIN agents a ON a.id=r.agent_id "
        "WHERE r.mode='run' ORDER BY r.id DESC LIMIT 8")
    orders = db.q("SELECT * FROM orders ORDER BY id DESC LIMIT 8")
    return render(request, "dashboard.html", {
        "counts": counts, "ok24": ok24, "fail24": fail24, "tokens7": tokens7,
        "recent": recent, "orders": orders, "kill_state": db.kv_get("kill_switch") == "1",
    })


@router.post("/killswitch")
async def killswitch(request: Request):
    form = await form_of(request)
    current = db.kv_get("kill_switch") == "1"
    new_state = not current
    db.kv_set("kill_switch", "1" if new_state else "0")
    db.event("warn" if new_state else "info", "kill-switch",
             "KILL SWITCH ENGAGED — the whole pride stops" if new_state else "Kill switch released — the pride may run again")
    audit(request, "kill-switch", "ON" if new_state else "OFF")
    return RedirectResponse(request.headers.get("referer") or PANEL + "/dashboard", status_code=302)


@router.post("/orders/add")
async def order_add(request: Request):
    form = await form_of(request)
    text = (form.get("text") or "").strip()
    if text:
        db.ex("INSERT INTO orders(text) VALUES(?)", [text[:2000]])
        audit(request, "order.add", text[:120])
    return RedirectResponse(PANEL + "/dashboard?msg=Order+recorded", status_code=302)


@router.post("/orders/{oid}/draft")
async def order_draft(request: Request, oid: int):
    o = db.one("SELECT * FROM orders WHERE id=?", [oid])
    if not o:
        return RedirectResponse(PANEL + "/dashboard", status_code=302)
    text, trace, tokens = providers.ask(
        f"Decompose this order into concrete AIKI tasks as a short numbered list. Order:\n{o['text']}",
        system="You are AIA, the Prime coordinator of the TarelGo agent pride. "
               "You turn the Architect's orders into concrete, short task lists for the Hunter (AIKI) agents. "
               "Answer with a numbered list only, no preamble.")
    db.ex("UPDATE orders SET suggestion=?, status='drafted' WHERE id=?",
          [(text or "providers failed: " + json.dumps(trace)[:300]), oid])
    audit(request, "order.draft", f"#{oid}")
    return RedirectResponse(PANEL + "/dashboard?msg=Draft+ready", status_code=302)


@router.post("/orders/{oid}/done")
async def order_done(request: Request, oid: int):
    db.ex("UPDATE orders SET status='done' WHERE id=?", [oid])
    audit(request, "order.done", f"#{oid}")
    return RedirectResponse(PANEL + "/dashboard", status_code=302)


@router.get("/watch")
def watch(request: Request):
    rows = scheduler.snapshot()
    # v0.4.0: sortable Watch columns; default = newest binding first.
    sort, d = sort_args(request, {"agent", "connect", "runs", "last", "created"}, "created")
    def key(r):
        b = r.get("binding") or {}
        last = r.get("last_run") or {}
        return {
            "agent": (r.get("agent_name") or "").lower(),
            "connect": (r.get("endpoint_label") or "").lower(),
            "runs": r.get("runs_today") or 0,
            "last": last.get("started_at") or "",
            "created": b.get("created_at") or "",
        }[sort]
    rows = sorted(rows, key=key, reverse=(d == "desc"))
    return render(request, "watch.html", {"rows": rows, "sort": sort, "dir": d})


@router.get("/journal")
def journal(request: Request):
    agent_f = request.query_params.get("agent", "")
    status_f = request.query_params.get("status", "")
    mode_f = request.query_params.get("mode", "")
    sql = "SELECT r.*, a.name AS agent_name, t.name AS task_name FROM runs r " \
          "JOIN agents a ON a.id=r.agent_id LEFT JOIN tasks t ON t.id=r.task_id WHERE 1=1"
    args: list = []
    if agent_f.isdigit():
        sql += " AND r.agent_id=?"
        args.append(int(agent_f))
    if status_f in ("ok", "fail", "waiting"):
        sql += " AND r.status=?"
        args.append(status_f)
    if mode_f in ("run", "dry"):
        sql += " AND r.mode=?"
        args.append(mode_f)
    # v0.4.0: clickable column headers; newest runs first by default.
    sort, d = sort_args(request, set(_RUN_SORT), "started")
    sql += " ORDER BY " + order_sql(_RUN_SORT, sort, d, "r.started_at DESC, r.id DESC") + " LIMIT 100"
    rows = db.q(sql, args)
    agents = db.q("SELECT id,name FROM agents ORDER BY name")
    return render(request, "journal.html", {
        "rows": rows, "agents": agents, "agent_f": agent_f,
        "status_f": status_f, "mode_f": mode_f, "sort": sort, "dir": d,
    })


@router.get("/runs/{run_id}")
def run_detail(request: Request, run_id: int):
    r = db.one(
        "SELECT r.*, a.name AS agent_name, t.name AS task_name FROM runs r "
        "JOIN agents a ON a.id=r.agent_id LEFT JOIN tasks t ON t.id=r.task_id WHERE r.id=?",
        [run_id])
    if not r:
        return RedirectResponse(PANEL + "/journal?err=Run+not+found", status_code=302)
    approval = None
    if r["status"] == "waiting":
        approval = db.one(
            "SELECT * FROM approvals WHERE run_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
            [run_id])
    return render(request, "run_detail.html", {"r": r, "approval": approval})


@router.post("/approvals/{aid}/resolve")
async def approval_resolve(request: Request, aid: int):
    form = await form_of(request)
    verdict = form.get("verdict", "")
    ap = db.one("SELECT * FROM approvals WHERE id=? AND status='pending'", [aid])
    if not ap:
        return RedirectResponse(PANEL + "/journal?err=Approval+not+found+or+already+resolved",
                                status_code=302)
    if verdict not in ("approve", "reject"):
        return RedirectResponse(PANEL + f"/runs/{ap['run_id']}?err=Unknown+verdict", status_code=302)
    approved = verdict == "approve"
    # resume_run owns the approval record: it marks the verdict and resumes
    audit(request, "approval.resolve", f"#{aid} {verdict}")
    ok, msg = runner.resume_run(ap["run_id"], approved=approved, verdict_by="admin",
                                approval_id=ap["id"])
    dest = "msg" if ok else "err"
    return RedirectResponse(PANEL + f"/runs/{ap['run_id']}?{dest}=" + msg.replace(" ", "+"),
                            status_code=302)


@router.get("/events")
def events_page(request: Request):
    sort, d = sort_args(request, set(_EVENT_SORT), "ts")
    rows = db.q("SELECT * FROM events ORDER BY " + order_sql(_EVENT_SORT, sort, d, "id DESC") + " LIMIT 100")
    return render(request, "events.html", {"rows": rows, "sort": sort, "dir": d})


@router.post("/events/read")
async def events_read(request: Request):
    db.ex("UPDATE events SET read=1 WHERE read=0")
    audit(request, "events.read-all")
    return RedirectResponse(PANEL + "/events", status_code=302)


@router.post("/events/{event_id}/delete")
async def event_delete(request: Request, event_id: int):
    """v0.4.0: events are logs — single + bulk delete, hard (no trash)."""
    db.ex("DELETE FROM events WHERE id=?", [event_id])
    audit(request, "events.delete", f"#{event_id}")
    return RedirectResponse(PANEL + "/events?msg=Event+deleted", status_code=302)


@router.post("/events/delete-bulk")
async def events_delete_bulk(request: Request):
    raw = getattr(request.state, "form", None)
    if raw is None:  # Guard normally parses every panel POST; belt and braces
        raw = await request.form()
    ids = [int(v) for v in raw.getlist("sel") if str(v).isdigit()] if hasattr(raw, "getlist") else []
    n = 0
    for eid in ids:
        db.ex("DELETE FROM events WHERE id=?", [eid])
        n += 1
    audit(request, "events.delete-bulk", f"x{n}")
    return RedirectResponse(PANEL + f"/events?msg=Deleted+{n}+event(s)", status_code=302)


# ------------------------------------------------------------------ cleanup
@router.get("/cleanup")
def cleanup_page(request: Request):
    # v0.4.0: sortable trash table (newest first by default).
    sort, d = sort_args(request, {"ts", "entity"}, "ts")
    direction = "ASC" if d == "asc" else "DESC"
    order = {"ts": f"id {direction}", "entity": f"entity {direction}, id {direction}"}.get(sort, f"id {direction}")
    trash_rows = db.q(f"SELECT * FROM trash ORDER BY {order} LIMIT 50")
    return render(request, "cleanup.html", {"trash_rows": trash_rows,
                                            "entities": sorted(cleanup.ENTITY_TABLES),
                                            "sort": sort, "dir": d})


@router.post("/cleanup/preview")
async def cleanup_preview(request: Request):
    form = await form_of(request)
    entity = form.get("entity", "")
    filters = {
        "breed": form.get("breed", ""), "status": form.get("status", ""),
        "older_than": form.get("older_than", ""), "silent_hours": form.get("silent_hours", "24"),
        "runaways": form.get("runaways"),
    }
    count = cleanup.preview(entity, filters)
    sort, d = sort_args(request, {"ts", "entity"}, "ts")
    return render(request, "cleanup.html", {
        "trash_rows": db.q("SELECT * FROM trash ORDER BY id DESC LIMIT 50"),
        "entities": sorted(cleanup.ENTITY_TABLES),
        "preview_entity": entity, "preview_count": count, "preview_filters": filters,
        "sort": sort, "dir": d,
    })


@router.post("/cleanup/execute")
async def cleanup_execute(request: Request):
    form = await form_of(request)
    entity = form.get("entity", "")
    confirm = (form.get("confirm", "") or "").strip()
    mode = form.get("mode", "soft")
    if entity not in cleanup.ENTITY_TABLES:
        return RedirectResponse(PANEL + "/cleanup?err=Unknown+entity", status_code=302)
    if mode == "hard" and confirm != "DELETE":
        return RedirectResponse(PANEL + "/cleanup?err=Hard+delete+requires+typing+DELETE", status_code=302)
    filters = {
        "breed": form.get("breed", ""), "status": form.get("status", ""),
        "older_than": form.get("older_than", ""), "silent_hours": form.get("silent_hours", "24"),
        "runaways": form.get("runaways"),
    }
    if mode == "hard":
        count = cleanup.hard_delete(entity, filters, runaways=bool(form.get("runaways")))
        audit(request, "cleanup.hard", f"{entity} x{count} {filters}")
        db.event("warn", "cleanup", f"Hard cleanup: {entity} x{count} (backup taken first)")
        msg = f"Hard-deleted {count} row(s) from {entity} — backup saved first"
    else:
        # soft path: move matching agent rows to trash
        count = 0
        if entity in cleanup.SOFT_ENTITIES:
            rows = db.q(f"SELECT id FROM {cleanup.ENTITY_TABLES[entity]}")
            for r in rows:
                if cleanup.soft_delete(entity, r["id"]):
                    count += 1
        else:
            count = cleanup.hard_delete(entity, filters)
        audit(request, "cleanup.soft", f"{entity} x{count}")
        db.event("info", "cleanup", f"Cleanup: {entity} x{count} moved to trash")
        msg = f"Moved {count} row(s) of {entity} to trash"
    return RedirectResponse(PANEL + f"/cleanup?msg={msg.replace(' ', '+')}", status_code=302)


@router.post("/trash/{tid}/restore")
async def trash_restore(request: Request, tid: int):
    cleanup.restore(tid)
    audit(request, "trash.restore", f"#{tid}")
    return RedirectResponse(PANEL + "/cleanup?msg=Restored", status_code=302)


@router.post("/trash/{tid}/purge")
async def trash_purge_item(request: Request, tid: int):
    cleanup.purge_trash_item(tid)
    audit(request, "trash.purge-item", f"#{tid}")
    return RedirectResponse(PANEL + "/cleanup?msg=Purged", status_code=302)


@router.post("/trash/purge-all")
async def trash_purge_all(request: Request):
    n = cleanup.purge_trash_all()
    audit(request, "trash.purge-all", f"x{n}")
    db.event("warn", "cleanup", f"Trash purged: {n} item(s) deleted forever")
    return RedirectResponse(PANEL + f"/cleanup?msg=Trash+purged+({n})", status_code=302)


# ------------------------------------------------------------------ settings
def _llm_rows() -> list[dict]:
    """v0.4.2: what the Settings page shows for each provider — the effective
    model (kv override or .env default), the masked stored key (if any) and
    whether the provider is ready. The clear key never leaves the server."""
    rows = []
    for name in ("gemini", "groq", "openrouter"):
        conf = providers.conf_for(name)
        enc = db.kv_get(f"llm_{name}_key", "")
        stored = crypto.decrypt(enc) if enc else ""
        rows.append({
            "name": name,
            "model": conf.get("model", ""),
            "key_mask": crypto.mask(stored) if stored else "",
            "has_env_key": bool(config.PROVIDERS[name]["key"]),
            "key_ok": bool(conf.get("key")),
            "status_hint": ("key found (.env or Settings) — joins the OR-chain"
                            if conf.get("key") else
                            "no key yet: paste one here or set it in .env"),
        })
    return rows


@router.get("/settings")
def settings_page(request: Request):
    backups = sorted(config.BACKUP_DIR.glob("backup-*.db"), reverse=True)
    from ..engine.runner import auto_quarantine_enabled
    return render(request, "settings.html", {
        "totp_enabled": security.totp_enabled(),
        "totp_secret": security.totp_secret() if not security.totp_enabled() else "",
        "totp_uri": security.totp_uri(security.totp_secret()) if not security.totp_enabled() else "",
        "qr": security.totp_qr_datauri(security.totp_secret()) if not security.totp_enabled() else "",
        "backups": [b.name for b in backups[:10]],
        "admin_path": config.ADMIN_PATH,
        "retention_days": config.RUNS_RETENTION_DAYS,
        "trash_days": config.TRASH_DAYS,
        "families_stamp": config.NEURO_FAMILIES_STAMP,
        "provider_order": ", ".join(providers.available_providers()) or "none configured",
        "https": config.HTTPS_ONLY,
        "allowlist": ", ".join(config.IP_ALLOWLIST) or "off",
        "auto_quarantine": auto_quarantine_enabled(),
        "fail_streak": config.RUNAWAY_FAIL_STREAK,
        "llm_providers": _llm_rows(),
        "llm_timeout": int(providers.timeout()),
        "llm_timeout_env": config.LLM_TIMEOUT_SEC,
        "provider_order_env": config.PROVIDER_ORDER and ",".join(config.PROVIDER_ORDER) or "gemini,groq,openrouter",
    })


@router.post("/settings/llm")
async def settings_llm(request: Request):
    """v0.4.2: models, keys and the LLM call timeout, editable from the
    Settings page. Overrides live in the kv store (keys Fernet-encrypted)
    and win over .env immediately — no restart. An empty key field keeps
    the stored value; the 'remove' checkbox deletes it; a model field is
    only saved when non-empty."""
    form = await form_of(request)
    for name in ("gemini", "groq", "openrouter"):
        model = (form.get(f"{name}_model") or "").strip()
        if model:
            db.kv_set(f"llm_{name}_model", model[:120])
        key = (form.get(f"{name}_key") or "").strip()
        if key:
            db.kv_set(f"llm_{name}_key", crypto.encrypt(key))
        if form.get(f"{name}_key_clear"):
            db.kv_del(f"llm_{name}_key")
    t = (form.get("llm_timeout") or "").strip()
    if t.isdigit():
        db.kv_set("llm_timeout_sec", str(max(10, min(600, int(t)))))
    audit(request, "settings.llm", "models/keys/timeout updated")
    db.event("info", "settings",
             "LLM providers updated from Settings — overrides are live, no restart needed")
    return RedirectResponse(PANEL + "/settings?msg=LLM+settings+saved", status_code=302)


@router.post("/settings/quarantine")
async def settings_quarantine(request: Request):
    """v0.3.6: 'Disable Auto-Quarantine' toggle (kv auto_quarantine, default
    on). Lets testers break agents freely without the pride freezing itself;
    AIA_AUTO_QUARANTINE=0 in .env overrides the toggle server-wide."""
    form = await form_of(request)
    on = form.get("auto_quarantine", "") == "1"
    db.kv_set("auto_quarantine", "1" if on else "0")
    audit(request, "settings.quarantine", "on" if on else "off")
    return RedirectResponse(PANEL + f"/settings?msg=Auto-quarantine+{'enabled' if on else 'disabled'}", status_code=302)


@router.post("/settings/tips")
async def settings_tips(request: Request):
    """v0.3.4: the 'Enable tooltips' preference (kv ui_tooltips, default on)."""
    form = await form_of(request)
    on = form.get("tooltips", "") == "1"
    db.kv_set("ui_tooltips", "1" if on else "0")
    audit(request, "settings.tips", "on" if on else "off")
    return RedirectResponse(PANEL + f"/settings?msg=Tooltips+{'enabled' if on else 'disabled'}", status_code=302)


@router.post("/settings/totp/confirm")
async def totp_confirm_route(request: Request):
    form = await form_of(request)
    code = form.get("code", "")
    secret = security.totp_secret()
    if security.totp_ok(secret, code):
        security.totp_confirm(secret)
        audit(request, "totp.enable")
        db.event("info", "security", "TOTP 2FA confirmed and enabled")
        return RedirectResponse(PANEL + "/settings?msg=TOTP+enabled", status_code=302)
    return RedirectResponse(PANEL + "/settings?err=Wrong+code+-+try+again", status_code=302)


@router.post("/settings/backup")
async def backup_now(request: Request):
    path = scheduler.backup("manual")
    audit(request, "backup.manual", path)
    return RedirectResponse(PANEL + f"/settings?msg=Backup+saved+{path.split('/')[-1]}", status_code=302)
