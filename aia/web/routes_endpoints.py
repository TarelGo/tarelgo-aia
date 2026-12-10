"""TarelGo AIA — connects (endpoints) routes.

Secrets: the API key is stored Fernet-encrypted; the UI shows and accepts
only the masked form (sk-****7f3a). Each connect carries a protocol (http /
https, v0.3.3), an outbound domain whitelist and a daily quota.

v0.4.0: sortable column headers (default: newest created first), a Used by
dependency column with real links, multi-select bulk delete, and the
Ecosystem Connector service type (tarelgo_gate — TarelGo Gate AI proxy with
the shared AIA_SERVICE_TOKEN).

v0.4.1: the Connects table is slimmed down — Auth / Key / Whitelist
columns moved into the edit form (a hover tooltip on the target cell keeps
a summary), and the Used by column renders horizontal badges instead of a
vertical list.
"""
import json

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import config, crypto, db
from ..engine import actions
from .app import PANEL, audit, form_of, order_sql, render, sort_args
from .deps import connect_dependencies

router = APIRouter()

# sort-key -> SQL ORDER BY expression ('used' is computed in Python below).
# v0.4.1: the 'auth' key is gone with its column — an old bookmark falls
# back to the default order instead.
_CONNECT_SORT = {
    "label": "label COLLATE NOCASE",
    "target": "host",
    "quota": "quota_daily",
    "status": "status",
    "created": "created_at {dir}, id {dir}",   # id breaks ties: SQLite seconds are coarse
}


@router.get("/connects")
def endpoints_list(request: Request):
    sort, d = sort_args(request, set(_CONNECT_SORT) | {"used"}, "created")
    rows = db.q("SELECT * FROM endpoints")
    stats = {}
    deps = {}
    for r in rows:
        used = db.one(
            "SELECT COUNT(*) c FROM runs x JOIN bindings b ON x.binding_id=b.id "
            "WHERE b.endpoint_id=? AND x.mode='run' AND date(x.started_at)=date('now','localtime')",
            [r["id"]])
        stats[r["id"]] = used["c"] if used else 0
        deps[r["id"]] = connect_dependencies(r)
    if sort == "used":
        rows = sorted(rows, key=lambda r: len(deps[r["id"]]), reverse=(d == "desc"))
    else:
        rows = db.q("SELECT * FROM endpoints ORDER BY " + order_sql(_CONNECT_SORT, sort, d, "created_at DESC, id DESC"))
    # v0.4.0: connects a delete was refused for (single or bulk) — the page
    # renders each of them with links to whatever still references them.
    blocked = [s for s in (request.query_params.get("blocked", "") or "").split(",") if s.strip().isdigit()]
    blocked_info = []
    for bid in blocked:
        e = db.one("SELECT * FROM endpoints WHERE id=?", [int(bid)])
        if e:
            blocked_info.append({"label": e["label"], "deps": connect_dependencies(e)})
    return render(request, "connects.html", {
        "rows": rows, "stats": stats, "deps": deps,
        "sort": sort, "dir": d, "blocked_info": blocked_info,
    })


@router.get("/connects/new")
def endpoint_new(request: Request):
    return render(request, "connect_form.html", {"e": None, "mask": ""})


@router.get("/connects/{ep_id}/edit")
def endpoint_edit(request: Request, ep_id: int):
    e = db.one("SELECT * FROM endpoints WHERE id=?", [ep_id])
    if not e:
        return RedirectResponse(PANEL + "/connects?err=Connect+not+found", status_code=302)
    return render(request, "connect_form.html", {"e": e, "mask": e["secret_mask"]})


def _parse_gate_base(base: str) -> tuple | None:
    """Ecosystem Connector: a single Base URL field instead of protocol/host/
    port/path. Returns (protocol, host, port, path) or None if invalid."""
    from urllib.parse import urlparse
    u = urlparse((base or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        return None
    port = u.port or (443 if u.scheme == "https" else 80)
    path = u.path or "/"
    return u.scheme, u.hostname, port, path


@router.post("/connects/save")
async def endpoint_save(request: Request):
    form = await form_of(request)
    ep_id = form.get("id", "")
    label = (form.get("label") or "").strip()
    if not label:
        return RedirectResponse(PANEL + "/connects?err=Label+required", status_code=302)
    # v0.4.0: service type. generic = manual host/port/path (as before);
    # tarelgo_gate = TarelGo Gate AI proxy (Ecosystem Connector) — the Base
    # URL is parsed into the same columns, auth is forced to bearer and the
    # engine falls back to the shared AIA_SERVICE_TOKEN for the secret.
    service_type = (form.get("service_type", "generic") or "generic").strip().lower()
    if service_type not in ("generic", "tarelgo_gate"):
        service_type = "generic"
    protocol = (form.get("protocol", "http") or "http").strip().lower()
    if protocol not in ("http", "https"):
        protocol = "http"
    # v0.3.6: network type. public = strict whitelist semantics;
    # internal = loopback/private targets allowed (Discourse in Docker etc.).
    network = (form.get("network", "public") or "public").strip().lower()
    if network not in ("public", "internal"):
        network = "public"
    host_header = (form.get("host_header", "") or "").strip()
    auth_type = form.get("auth_type", "none")

    if service_type == "tarelgo_gate":
        parsed = _parse_gate_base(form.get("base_url", ""))
        if not parsed:
            return RedirectResponse(
                PANEL + "/connects?err=Gate+connector+needs+a+valid+Base+URL+(https://...)", status_code=302)
        protocol, host, port, path = parsed
        auth_type = "bearer"
    else:
        # An empty port silently defaults to the protocol's well-known port.
        raw_port = (form.get("port") or "").strip()
        try:
            port = int(raw_port) if raw_port else (443 if protocol == "https" else 80)
        except ValueError:
            return RedirectResponse(PANEL + "/connects?err=Port+must+be+a+number", status_code=302)
        host = form.get("host", "").strip()
        path = form.get("path", "/") or "/"
    domains = ",".join(d.strip() for d in (form.get("domains", "") or "").split(",") if d.strip())
    secret_new = form.get("secret_new", "")
    fields = {
        "label": label,
        "etype": form.get("etype", "http"),
        "protocol": protocol,
        "network": network,
        "host_header": host_header,
        "service_type": service_type,
        "host": host,
        "port": port,
        "path": path,
        "auth_type": auth_type,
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


def _delete_refusal(request: Request, e) -> RedirectResponse:
    """v0.4.0: a connect still referenced by bindings/templates/tasks is not
    deleted — the error carries links to every dependent element."""
    deps = connect_dependencies(e)
    audit(request, "connect.delete-blocked",
          f"#{e['id']} {e['label']} still used by {len(deps)} element(s)")
    return RedirectResponse(
        PANEL + f"/connects?err=Connect+'{e['label']}'+is+still+referenced+-+unbind+first&blocked={e['id']}",
        status_code=302)


@router.post("/connects/{ep_id}/delete")
async def endpoint_delete(request: Request, ep_id: int):
    e = db.one("SELECT * FROM endpoints WHERE id=?", [ep_id])
    if not e:
        return RedirectResponse(PANEL + "/connects", status_code=302)
    if connect_dependencies(e):
        return _delete_refusal(request, e)
    from ..engine.cleanup import soft_delete
    soft_delete("endpoints", ep_id)
    audit(request, "connect.delete", f"#{ep_id} -> trash")
    return RedirectResponse(PANEL + "/connects?msg=Connect+moved+to+trash", status_code=302)


@router.post("/connects/delete-bulk")
async def endpoint_delete_bulk(request: Request):
    """v0.4.0: multi-select delete. Referenced connects are skipped (never
    half-deleted); the page then lists them with links to their dependents."""
    raw = getattr(request.state, "form", None)
    if raw is None:  # Guard normally parses every panel POST; belt and braces
        raw = await request.form()
    ids = []
    if hasattr(raw, "getlist"):
        ids = [int(v) for v in raw.getlist("sel") if str(v).isdigit()]
    from ..engine.cleanup import soft_delete
    moved, blocked = 0, []
    for ep_id in ids:
        e = db.one("SELECT * FROM endpoints WHERE id=?", [ep_id])
        if not e:
            continue
        if connect_dependencies(e):
            blocked.append(ep_id)
            continue
        soft_delete("endpoints", ep_id)
        moved += 1
    audit(request, "connect.delete-bulk", f"moved={moved} blocked={len(blocked)}")
    url = PANEL + f"/connects?msg=Moved+{moved}+connect(s)+to+trash"
    if blocked:
        url += f"&err={len(blocked)}+connect(s)+are+still+referenced&blocked={','.join(map(str, blocked))}"
    return RedirectResponse(url, status_code=302)
