"""TarelGo AIA — connects (endpoints) routes.

Secrets: the API key is stored Fernet-encrypted; the UI shows and accepts
only the masked form (sk-****7f3a). Each connect carries a protocol (http /
https, v0.3.3), an outbound domain whitelist and a daily quota.
"""
import json

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import crypto, db
from ..engine import actions
from .app import PANEL, audit, form_of, render

router = APIRouter()


@router.get("/connects")
def endpoints_list(request: Request):
    rows = db.q("SELECT * FROM endpoints ORDER BY label COLLATE NOCASE")
    stats = {}
    for r in rows:
        used = db.one(
            "SELECT COUNT(*) c FROM runs x JOIN bindings b ON x.binding_id=b.id "
            "WHERE b.endpoint_id=? AND x.mode='run' AND date(x.started_at)=date('now','localtime')",
            [r["id"]])
        stats[r["id"]] = used["c"] if used else 0
    return render(request, "connects.html", {"rows": rows, "stats": stats})


@router.get("/connects/new")
def endpoint_new(request: Request):
    return render(request, "connect_form.html", {"e": None, "mask": ""})


@router.get("/connects/{ep_id}/edit")
def endpoint_edit(request: Request, ep_id: int):
    e = db.one("SELECT * FROM endpoints WHERE id=?", [ep_id])
    if not e:
        return RedirectResponse(PANEL + "/connects?err=Connect+not+found", status_code=302)
    return render(request, "connect_form.html", {"e": e, "mask": e["secret_mask"]})


@router.post("/connects/save")
async def endpoint_save(request: Request):
    form = await form_of(request)
    ep_id = form.get("id", "")
    label = (form.get("label") or "").strip()
    if not label:
        return RedirectResponse(PANEL + "/connects?err=Label+required", status_code=302)
    protocol = (form.get("protocol", "http") or "http").strip().lower()
    if protocol not in ("http", "https"):
        protocol = "http"
    # v0.3.6: network type. public = strict whitelist semantics;
    # internal = loopback/private targets allowed (Discourse in Docker etc.).
    network = (form.get("network", "public") or "public").strip().lower()
    if network not in ("public", "internal"):
        network = "public"
    host_header = (form.get("host_header", "") or "").strip()
    # An empty port silently defaults to the protocol's well-known port.
    raw_port = (form.get("port") or "").strip()
    try:
        port = int(raw_port) if raw_port else (443 if protocol == "https" else 80)
    except ValueError:
        return RedirectResponse(PANEL + "/connects?err=Port+must+be+a+number", status_code=302)
    domains = ",".join(d.strip() for d in (form.get("domains", "") or "").split(",") if d.strip())
    secret_new = form.get("secret_new", "")
    fields = {
        "label": label,
        "etype": form.get("etype", "http"),
        "protocol": protocol,
        "network": network,
        "host_header": host_header,
        "host": form.get("host", "").strip(),
        "port": port,
        "path": form.get("path", "/") or "/",
        "auth_type": form.get("auth_type", "none"),
        "domains": json.dumps([d for d in domains.split(",") if d]),
        "quota_daily": max(1, int(form.get("quota_daily", "10") or 10)),
        "status": form.get("status", "active"),
        "notes": form.get("notes", ""),
    }
    if ep_id:
        e_old = db.one("SELECT * FROM endpoints WHERE id=?", [ep_id])
        if not e_old:
            return RedirectResponse(PANEL + "/connects", status_code=302)
        sets = ", ".join(f"{k}=?" for k in fields)
        db.ex(f"UPDATE endpoints SET {sets} WHERE id=?", list(fields.values()) + [ep_id])
        if secret_new and secret_new != (e_old["secret_mask"] or ""):
            db.ex("UPDATE endpoints SET secret_enc=?, secret_mask=? WHERE id=?",
                  [crypto.encrypt(secret_new), crypto.mask(secret_new), ep_id])
        audit(request, "connect.update", f"#{ep_id} {label}")
        msg = f"Connect '{label}' updated"
    else:
        cols = ", ".join(fields)
        ph = ", ".join("?" for _ in fields)
        ep_id = db.ex(f"INSERT INTO endpoints({cols}) VALUES({ph})", list(fields.values()))
        if secret_new:
            db.ex("UPDATE endpoints SET secret_enc=?, secret_mask=? WHERE id=?",
                  [crypto.encrypt(secret_new), crypto.mask(secret_new), ep_id])
        audit(request, "connect.create", f"#{ep_id} {label}")
        db.event("info", "connect", f"New connect registered: {label}")
        msg = f"Connect '{label}' created"
    return RedirectResponse(PANEL + f"/connects?msg={msg.replace(' ', '+')}", status_code=302)


@router.post("/connects/{ep_id}/test")
async def endpoint_test(request: Request, ep_id: int):
    # v0.3.3: the Test button now rides actions.probe() — the same protocol,
    # whitelist and auth rules as real scheduled actions. It used to send an
    # anonymous http:// GET, which made protected APIs look broken.
    e = db.one("SELECT * FROM endpoints WHERE id=?", [ep_id])
    if not e:
        return RedirectResponse(PANEL + "/connects", status_code=302)
    ok, result = actions.probe(e)
    level = "info" if ok else ("warn" if result.startswith("HTTP") else "error")
    db.event(level, "connect-test", f"[{e['label']}] {result}")
    audit(request, "connect.test", f"#{ep_id} {result[:200]}")
    return RedirectResponse(PANEL + f"/connects?msg={('Test: ' + result)[:80].replace(' ', '+')}", status_code=302)


@router.post("/connects/{ep_id}/delete")
async def endpoint_delete(request: Request, ep_id: int):
    linked = db.one("SELECT COUNT(*) c FROM bindings WHERE endpoint_id=?", [ep_id])["c"]
    if linked:
        return RedirectResponse(
            PANEL + "/connects?err=This+connect+is+bound+to+" + str(linked) +
            "+AIKI+binding(s)+-+unbind+first", status_code=302)
    from ..engine.cleanup import soft_delete
    soft_delete("endpoints", ep_id)
    audit(request, "connect.delete", f"#{ep_id} -> trash")
    return RedirectResponse(PANEL + "/connects?msg=Connect+moved+to+trash", status_code=302)
