"""TarelGo AIA — operations: dashboard, watch, journal, events, kill switch,
cleanup/trash, settings (TOTP, backups), order box for the master AIA.

v1.0.0: the Dashboard became the COMMAND DECK — big tiles, the frequently
touched state (pride, fleet counts, 24h results, HITL queue) renders inline
on top, deeper sections (plugin fleet, schedule, events, orders, recent
runs, system readout) lazy-load into their tiles through HTMX from
GET /partials/dash/<section> as they scroll into view. The partial door is
GET-only over a hardcoded whitelist — an unknown section is a 404, the deck
fails closed like every other surface.

v1.8.1: the first tile of the Deck is the LLM PROVIDER lamp — can the pride
think right now, at what latency, how many tokens went where and what is
left on the provider (aia/engine/provider_health.py; page renders never
block on the network). The welcome tour bounces the very first visit once
(aia/web/routes_welcome.py), then degrades to a banner.
"""
import json
import time
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse

from .. import config, crypto, db, security
from ..engine import cleanup, provider_health, providers, runner, scheduler
from .app import BOOT_TS, PANEL, audit, form_of, order_sql, render, sort_args
from .provider_catalog import CATALOG, group_of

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


# -------------------------------------------------- command deck helpers
def _human_size(n: float) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _human_uptime(seconds: float) -> str:
    minutes = int(seconds // 60)
    days, hours, mins = minutes // 1440, (minutes % 1440) // 60, minutes % 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def _human_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _plugins_summary() -> dict:
    """Tile data for the plugin fleet: headline counts plus a capped chip
    roster (the tile shows the state at a glance; the full table, secrets
    and switches live on the Plugins page)."""
    rows = db.q("SELECT name, version, status, enabled FROM plugins "
                "ORDER BY enabled DESC, name COLLATE NOCASE")
    enabled = sum(1 for r in rows if r["enabled"])
    status_counts = {"loaded": 0, "degraded": 0, "error": 0}
    for r in rows:
        if r["status"] in status_counts:
            status_counts[r["status"]] += 1
    return {
        "total": len(rows),
        "enabled": enabled,
        "loaded": status_counts["loaded"],
        "degraded": status_counts["degraded"],
        "error": status_counts["error"],
        "chips": [{"name": r["name"], "status": r["status"],
                   "version": r["version"], "enabled": bool(r["enabled"])}
                  for r in rows[:24]],
        "more": max(0, len(rows) - 24),
        "off": not config.PLUGINS_ON,
    }


@router.get("/dashboard")
def dashboard(request: Request):
    """The Command Deck: tier 1 tiles render inline — the LLM provider lamp
    (the mind of the pride), pride/kill state, the AIKI/NEURO counts, 24h
    run results, the HITL queue and the token spend. Everything below the
    fold is a lazy HTMX tile. The very first visit bounces to the welcome
    tour exactly once."""
    # v1.8.1: the one-time bounce into the welcome tour. tour_seen is set by
    # the tour page itself, tour_done by its finish button — after that the
    # Deck only shows a dismissible banner, never a lockout.
    if db.kv_get("tour_done", "") != "1" and db.kv_get("tour_seen", "") == "":
        return RedirectResponse(PANEL + "/welcome", status_code=302)
    counts = {
        "aia": db.one("SELECT COUNT(*) c FROM agents WHERE breed='aia'")["c"],
        "aiki": db.one("SELECT COUNT(*) c FROM agents WHERE breed='aiki' AND status='active'")["c"],
        "neuro": db.one("SELECT COUNT(*) c FROM agents WHERE breed='neuro' AND status='active'")["c"],
    }
    runs24 = db.q(
        "SELECT status, COUNT(*) c FROM runs WHERE mode='run' AND started_at >= datetime('now','localtime','-1 day') GROUP BY status")
    ok24 = sum(r["c"] for r in runs24 if r["status"] == "ok")
    fail24 = sum(r["c"] for r in runs24 if r["status"] == "fail")
    total24 = ok24 + fail24
    ok_rate = round(100 * ok24 / total24) if total24 else 100
    tokens7 = db.one(
        "SELECT COALESCE(SUM(tokens),0) t FROM runs WHERE started_at >= datetime('now','localtime','-7 day')")["t"]
    squads = [r["squad"] for r in db.q(
        "SELECT DISTINCT squad FROM agents WHERE squad<>'' ORDER BY squad COLLATE NOCASE")]
    paused = [s for s in db.kv_get("paused_squads", "").split(",") if s.strip()]
    # v1.8.2: one snapshot read feeds the whole Deck — the lamp, the spend
    # rows and the monthly token budget (what is LEFT) all come from it.
    snap = provider_health.snapshot()
    spend = snap.get("spend") or provider_health.spend()
    return render(request, "dashboard.html", {
        "counts": counts, "ok24": ok24, "fail24": fail24, "total24": total24,
        "ok_rate": ok_rate, "tokens7": tokens7,
        "tokens_h": _human_tokens(int(tokens7 or 0)),
        "tokens24_h": _human_tokens(int(spend["h24"])),
        "tokens30_h": _human_tokens(int(spend["d30"])),
        "tokens_all": spend["all"],
        "tokens_all_h": _human_tokens(spend["all"]),
        "llm": snap,
        "llm_budget": snap.get("budget") or {},
        "llm_lamp": snap.get("lamp") or provider_health.lamp_class(snap),
        "llm_balance": provider_health.fmt_balance(snap.get("balance")),
        "tour_done": db.kv_get("tour_done", "") == "1",
        "approvals_pending": db.one("SELECT COUNT(*) c FROM approvals WHERE status='pending'")["c"],
        "waiting_runs": db.one("SELECT COUNT(*) c FROM runs WHERE mode='run' AND status='waiting'")["c"],
        "squads_total": len(squads), "squads_paused": len(paused),
        "scheduler_on": config.SCHEDULER_ON, "plugins_on": config.PLUGINS_ON,
    })


# ------------------------------------------------ lazy Command Deck tiles
def _partial_plugins(request: Request) -> dict:
    return {"plugins": _plugins_summary()}


def _partial_schedule(request: Request) -> dict:
    """Next grazing windows: in-window first, then today's upcoming starts,
    then closed/missed/rest days. Tile-bounded to 8 rows."""
    rows = []
    for r in scheduler.snapshot():
        b = r.get("binding") or {}
        per_day = b.get("runs_per_day") or 1
        start = r.get("effective_start")
        done = int(r.get("runs_today") or 0)
        if r.get("in_window"):
            label, badge, when = "IN WINDOW", "green", start or "now"
            rank = 0
        elif r.get("weekday_ok") and not r.get("window_passed") and start:
            label, badge, when = "SCHEDULED", "blue", start
            rank = 1
        elif r.get("window_passed"):
            label, badge, when = (("DONE TODAY", "grey", "window closed") if done
                                  else ("MISSED", "amber", "0 runs in window"))
            rank = 2
        elif not r.get("weekday_ok"):
            label, badge, when = "OFF TODAY", "grey", "rest day"
            rank = 3
        else:
            label, badge, when = "NO WINDOW", "grey", "never scheduled"
            rank = 3
        rows.append({"agent": r.get("agent_name") or "?",
                     "endpoint": r.get("endpoint_label") or "?",
                     "when": when, "today": f"{done}/{per_day}",
                     "label": label, "badge": badge,
                     "_rank": rank, "_start": start or "99:99"})
    rows.sort(key=lambda x: (x["_rank"], x["_start"], x["agent"].lower()))
    for r in rows:
        r.pop("_rank")
        r.pop("_start")
    return {"sched": rows[:8]}


def _partial_events(request: Request) -> dict:
    rows = [{"ts": e["ts"], "level": e["level"], "kind": e["kind"],
             "msg": (e["message"] or "")[:120],
             "badge": {"warn": "amber", "error": "red", "info": "blue"}.get(e["level"], "grey")}
            for e in db.q("SELECT * FROM events ORDER BY id DESC LIMIT 5")]
    return {"latest_events": rows}


def _partial_orders(request: Request) -> dict:
    return {"orders": db.q("SELECT * FROM orders ORDER BY id DESC LIMIT 8")}


def _partial_runs(request: Request) -> dict:
    recent = db.q(
        "SELECT r.*, a.name AS agent_name FROM runs r JOIN agents a ON a.id=r.agent_id "
        "WHERE r.mode='run' ORDER BY r.id DESC LIMIT 8")
    return {"recent": recent}


def _partial_system(request: Request) -> dict:
    """The technical readout strip: kernel, uptime, storage, provider chain,
    security posture, retention and the backup state."""
    from ..engine.runner import auto_quarantine_enabled
    backups = sorted(config.BACKUP_DIR.glob("backup-*.db"), reverse=True)
    return {
        "uptime": _human_uptime(time.time() - BOOT_TS),
        "db_size": _human_size(config.DB_PATH.stat().st_size if config.DB_PATH.exists() else 0),
        "provider_chain": ", ".join(providers.available_providers()) or "none configured",
        "https_on": config.HTTPS_ONLY,
        "allowlist_on": bool(config.IP_ALLOWLIST),
        "auto_q": auto_quarantine_enabled(),
        "fail_streak": config.RUNAWAY_FAIL_STREAK,
        "retention": config.RUNS_RETENTION_DAYS,
        "trash_days": config.TRASH_DAYS,
        "backups_n": len(backups),
        "last_backup": (backups[0].name.replace("backup-", "").replace(".db", "")
                        if backups else "—"),
        "trash_rows": db.one("SELECT COUNT(*) c FROM trash")["c"],
        "scheduler_on": config.SCHEDULER_ON,
    }


# hardcoded whitelist — the lazy door serves exactly these sections, 404 otherwise
_DASH_SECTIONS = {
    "plugins": _partial_plugins,
    "schedule": _partial_schedule,
    "events": _partial_events,
    "orders": _partial_orders,
    "runs": _partial_runs,
    "system": _partial_system,
}


@router.get("/partials/dash/{section}")
def dash_partial(request: Request, section: str):
    build = _DASH_SECTIONS.get(section)
    if not build:
        return PlainTextResponse("Not found", status_code=404)
    return render(request, f"dash_{section}.html", build(request))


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
               "Answer with a numbered list only, no preamble.",
        meta={"source": "ops"})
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
    # v0.8.0: squads on the patrol page — pause/release one team without
    # touching the global kill switch.
    squads = [r["squad"] for r in
              db.q("SELECT DISTINCT squad FROM agents WHERE squad<>'' ORDER BY squad COLLATE NOCASE")]
    paused = [s for s in db.kv_get("paused_squads", "").split(",") if s.strip()]
    return render(request, "watch.html", {"rows": rows, "sort": sort, "dir": d,
                                          "squads": squads, "paused_squads": paused})


@router.post("/squads/pause")
async def squad_pause(request: Request):
    """v0.8.0: pause or release ONE squad (the forum swarm goes quiet, the
    hunter team keeps working). Case-insensitive label; the global kill
    switch is untouched. Audited + announced in the event bell."""
    form = await form_of(request)
    squad = " ".join((form.get("squad") or "").split())[:40]
    state = (form.get("state") or "").strip()
    if not squad or state not in ("on", "off"):
        return RedirectResponse(PANEL + "/watch?err=Squad+and+state+required", status_code=302)
    current = [s for s in db.kv_get("paused_squads", "").split(",") if s.strip()]
    key = squad.lower()
    rest = [s for s in current if s.strip().lower() != key]
    if state == "on" and key not in [s.lower() for s in rest]:
        rest.append(squad)
    db.kv_set("paused_squads", ",".join(rest))
    n = db.one("SELECT COUNT(*) c FROM agents WHERE squad<>'' AND lower(squad)=?", [key])
    if state == "on":
        db.event("warn", "watch",
                 f"Squad '{squad}' paused — {n['c'] if n else 0} agent(s) skip the schedule "
                 f"(kill switch untouched)")
        audit(request, "squad.pause", squad)
    else:
        db.event("info", "watch", f"Squad '{squad}' released — the team may run again")
        audit(request, "squad.resume", squad)
    return RedirectResponse(request.headers.get("referer") or PANEL + "/watch", status_code=302)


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
    audit(request, "approval.resolve", f"#{aid} {verdict}")
    if not ap["run_id"]:
        # v0.6.0: run-less approval created by a plugin (ctx.approval_request,
        # API 2.0). There is no run to resume — the kernel records the verdict
        # directly; the creating plugin reads it via ctx.approval_result.
        db.ex("UPDATE approvals SET status=?, verdict_by=?, "
              "resolved_at=datetime('now','localtime') WHERE id=?",
              ["approved" if approved else "rejected", "admin", aid])
        from ..plugins import events
        events.emit("approval.granted" if approved else "approval.denied",
                    {"approval": aid, "run_id": None, "by": "admin"})
        return RedirectResponse(PANEL + "/journal?msg=Verdict+recorded+for+plugin+approval"
                                .replace(" ", "+"), status_code=302)
    # resume_run owns the approval record: it marks the verdict and resumes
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
    whether the provider is ready. The clear key never leaves the server.
    v1.8.1: the effective base URL + the kv-override flag + the last lamp
    check ride along, and the row order is the OR-chain order.
    v1.8.2: each row carries its catalog card (region badge, label, the key
    desk URL) — the Settings table and the tour grid stay one source of
    truth (aia/web/provider_catalog.py)."""
    snap = provider_health.snapshot()
    rows = []
    for name in provider_health.NAMES:
        conf = providers.conf_for(name)
        enc = db.kv_get(f"llm_{name}_key", "")
        stored = crypto.decrypt(enc) if enc else ""
        is_local = name == "local"
        card = CATALOG.get(name) or {}
        needs_base = bool(card.get("needs_base"))
        ready = bool(conf.get("key")) or \
            ((is_local or needs_base) and conf.get("base") and conf.get("model"))
        region = group_of(name)
        hint = ("base URL set — joins the OR-chain (no API key needed)"
                if (is_local or name == "custom") and ready else
                "set a base URL here or LOCAL_LLM_BASE_URL in .env to join the chain"
                if is_local else
                "the universal slot: base + model required, key optional — joins the chain when both are set"
                if name == "custom" else
                "key found (.env or Settings) — joins the OR-chain"
                if conf.get("key") else
                "no key yet: paste one here or set it in .env")
        check = (snap.get("providers") or {}).get(name) or {}
        rows.append({
            "name": name,
            "label": card.get("label") or name.upper(),
            "region": region,
            "model": conf.get("model", ""),
            "base": conf.get("base", ""),
            "base_kv": bool(db.kv_get(f"llm_{name}_base", "")),
            "key_mask": crypto.mask(stored) if stored else "",
            "has_env_key": bool(config.PROVIDERS[name]["key"]),
            "key_ok": ready,
            "key_url": card.get("key_url", ""),
            "key_label": card.get("key_label", ""),
            "models_hint": ", ".join(card.get("models") or []),
            "status_hint": hint,
            "check_status": check.get("status", ""),
            "check_detail": (check.get("detail") or "")[:160],
            "check_ms": check.get("latency_ms", 0),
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
        "llm_budget": provider_health.budget(),
        "llm_timeout": int(providers.timeout()),
        "llm_timeout_env": config.LLM_TIMEOUT_SEC,
        "provider_order_env": config.PROVIDER_ORDER and ",".join(config.PROVIDER_ORDER) or "deepseek,zai,local,gemini,groq,openrouter,qwen,moonshot,openai,custom",
    })


@router.post("/settings/llm")
async def settings_llm(request: Request):
    """v0.4.2: models, keys and the LLM call timeout, editable from the
    Settings page. Overrides live in the kv store (keys Fernet-encrypted)
    and win over .env immediately — no restart. An empty key field keeps
    the stored value; the 'remove' checkbox deletes it; a model field is
    only saved when non-empty.
    v1.8.1: the base URL is editable too (https remote, plain http loopback
    only — providers.valid_base is the single validator).
    v1.8.2: the loop walks all ten chain members (the CN tier, the local
    host, the global flavors and the custom slot) and the monthly token
    budget joins the timeout at the bottom of the table."""
    form = await form_of(request)
    for name in provider_health.NAMES:
        model = (form.get(f"{name}_model") or "").strip()
        if model:
            db.kv_set(f"llm_{name}_model", model[:120])
        key = (form.get(f"{name}_key") or "").strip()
        if key:
            db.kv_set(f"llm_{name}_key", crypto.encrypt(key))
        if form.get(f"{name}_key_clear"):
            db.kv_del(f"llm_{name}_key")
        base = (form.get(f"{name}_base") or "").strip()
        if base:
            good = providers.valid_base(base)
            if not good:
                return RedirectResponse(
                    PANEL + "/settings?err="
                    f"{name}:+base+URL+must+be+https+or+a+loopback+http+address",
                    status_code=302)
            db.kv_set(f"llm_{name}_base", good)
        if form.get(f"{name}_base_clear"):
            db.kv_del(f"llm_{name}_base")
    t = (form.get("llm_timeout") or "").strip()
    if t.isdigit():
        db.kv_set("llm_timeout_sec", str(max(10, min(600, int(t)))))
    # v1.8.2: the monthly token budget (tokens; 0 = off) — the "tokens left"
    # line on the Deck counts against the rolling 30-day spend.
    b = (form.get("llm_budget") or "").strip()
    if b.isdigit():
        db.kv_set("llm_budget_tokens", str(max(0, min(10000000000, int(b)))))
    audit(request, "settings.llm", "models/keys/bases/timeout/budget updated")
    db.event("info", "settings",
             "LLM providers updated from Settings — overrides are live, no restart needed")
    return RedirectResponse(PANEL + "/settings?msg=LLM+settings+saved", status_code=302)


@router.post("/settings/llm-test")
async def settings_llm_test(request: Request):
    """v1.8.1: the 'Test now' button (Settings table + the Deck lamp tile).
    One synchronous probe of ONE provider (<= 8s), the result lands in the
    cached snapshot so every lamp on the panel updates at once."""
    form = await form_of(request)
    name = (form.get("provider") or "").strip()
    if name not in provider_health.NAMES:
        return RedirectResponse(PANEL + "/settings?err=Unknown+provider", status_code=302)
    res = provider_health.refresh_sync(name)
    head = (res.get("providers") or {}).get(name) or {}
    ok = head.get("status") == "ok"
    detail = (head.get("detail") or head.get("status") or "unknown")[:120]
    audit(request, "settings.llm-test", f"{name}: {head.get('status')}")
    if ok:
        ok_text = f"{name}: OK {head.get('latency_ms', 0)}ms — {detail}"
        return RedirectResponse(PANEL + "/settings?msg=" + quote(ok_text),
                                status_code=302)
    err_text = f"{name}: {head.get('status')} — {detail}"
    return RedirectResponse(PANEL + "/settings?err=" + quote(err_text),
                            status_code=302)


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
