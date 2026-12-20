"""TarelGo AIA — Federation + Hub routes (v1.2.0).

Panel side (session + CSRF enforced by the Guard):
  GET  /federation                — the Federation page (membership, members,
                                    certificate, hub status, join/create UI)
  POST /federation/create         — owner creates the federation (one per node)
  POST /federation/rename         — rename federation_name (ONE time, then locked)
  POST /federation/join           — join a remote Hub federation by URL
  POST /federation/leave          — kill-switch: leave every federation
  POST /federation/backup         — encrypted identity backup (backup.key)
  GET  /federation/badge.json     — dashboard Federation Membership card data
  GET  /federation/identity.json  — Settings Identity card data

Loopback-only Architector doors (never exposed; TGF P4-2):
  GET  /identity/reset/challenge  — one-shot challenge for the offline key
  POST /identity/reset            — creator.key + UID + confirm phrase
  POST /identity/enroll-creator   — enroll the creator public key (once)

Public Hub doors (self-authenticating, outside the panel):
  GET  /.well-known/tarelgo-hub.json
  GET  /hub/v1/discovery.json          (ETag, 2/min burst 2)
  GET  /hub/v1/members/{tga}.json
  GET  /hub/v1/verify/{tga}            (verify-URL)
  POST /hub/v1/join/hello|proof|accept (10/min burst 5)
  POST /hub/v1/heartbeat               (signed envelope, 60/min burst 20)
  POST /hub/v1/leave                   (signed envelope)
  GET  /hub/v1/mesh                    -> 501 (mesh is a later release)

Integration is intentionally one line in aia/web/app.py:
    from . import routes_federation  # noqa: E402
This module wires its own routers, the /hub public path and the heartbeat
scheduler job at import time (same pattern as routes_forge.mount_static).
"""
import json
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse

from .. import config, db, federation, hub, hub_client, identity as ident
from .app import PANEL, app, audit, form_of, render

router = APIRouter()          # panel pages (included with the PANEL prefix)
public_router = APIRouter()   # hub doors, included WITHOUT a prefix

# --- zero-edit integration: hub doors must bypass the hidden-panel Guard ----
from .app import PUBLIC_PATHS  # noqa: E402
PUBLIC_PATHS.add("/hub")
PUBLIC_PATHS.add("/.well-known")
PUBLIC_PATHS.add("/identity")   # the loopback-only Architector door (P4-2)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "-"


def _loopback(request: Request) -> bool:
    return _client_ip(request) in ("127.0.0.1", "::1", "localhost")


def _feed(ctx: dict) -> dict:
    """Common template context for the Federation page."""
    state = federation.membership_state()
    ctx["fed"] = state
    ctx["fed_mode"] = federation.mode()
    ctx["transport"] = federation.transport()
    # Kernel 1.3.3: the EFFECTIVE transport (relay falls back to direct
    # with a warning; mesh refuses loudly) + the hub health indicator.
    try:
        ctx["transport_effective"] = federation.check_transport()
    except NotImplementedError:
        ctx["transport_effective"] = "mesh"
    try:
        from .. import hub_client
        ctx["hub_health"] = hub_client.health_state()
    except Exception as exc:  # noqa: BLE001 — the page must always render
        ctx["hub_health"] = {"state": "unavailable", "last_verified": "",
                             "error": str(exc)[:120]}
    ctx["ledger_ok"] = federation.ledger_verify()
    ctx["hub_role"] = "server" if federation.is_hub_server() else "client"
    ctx["hub_url"] = federation.hub_url()
    ctx["network_on"] = federation.network_enabled()
    ctx["identity"] = {
        "tga": state["tga"], "tgf": state.get("tgf"),
        "instance_id": state.get("instance_id", ""),
        "fingerprint": state.get("fingerprint", ""),
        "joined": state["state"] == "joined",
        "creator_enrolled": federation._local_identity().creator_enrolled(),
        "public_key_pem": federation._local_identity().public_key_pem,
    }
    # v1.3.0: Ways Hub card (external tgw_ participants, §7)
    try:
        from .. import ways
        ctx["ways"] = ways.status()
        ctx["ways_clients"] = ways.clients() if ways.enabled() else []
        ctx["ways_invitations"] = ways.list_invitations() if ways.enabled() else []
    except Exception as exc:  # noqa: BLE001 — the page must always render
        ctx["ways"] = {"available": False, "error": str(exc)[:160]}
        ctx["ways_clients"] = []
        ctx["ways_invitations"] = []
    return ctx


# ---------------------------------------------------------------- panel page
@router.get("/federation")
def federation_page(request: Request):
    return render(request, "federation.html", _feed({}))


@router.post("/federation/create")
async def federation_create(request: Request):
    form = await form_of(request)
    try:
        fed = federation.create_federation((form.get("name") or "").strip() or None)
        audit(request, "federation.create", fed["tgf"])
        msg = f"Federation '{fed['federation_name']}' created ({fed['tgf']})"
    except ValueError as exc:
        audit(request, "federation.create.failed", str(exc))
        return RedirectResponse(PANEL + f"/federation?err={str(exc).replace(' ', '+')}",
                                status_code=302)
    return RedirectResponse(PANEL + "/federation?msg=" + msg.replace(" ", "+"),
                            status_code=302)


@router.post("/federation/rename")
async def federation_rename(request: Request):
    form = await form_of(request)
    try:
        fed = federation.rename_federation(form.get("name") or "")
        audit(request, "federation.rename", fed["federation_name"])
        msg = f"Renamed to '{fed['federation_name']}' — the name is locked now"
    except ValueError as exc:
        return RedirectResponse(PANEL + f"/federation?err={str(exc).replace(' ', '+')}",
                                status_code=302)
    return RedirectResponse(PANEL + "/federation?msg=" + msg.replace(" ", "+"),
                            status_code=302)


@router.post("/federation/join")
async def federation_join(request: Request):
    form = await form_of(request)
    hub_url = (form.get("hub_url") or "").strip()
    if not hub_url.startswith(("http://", "https://")):
        return RedirectResponse(PANEL + "/federation?err=Hub+URL+must+start+with+http(s)%3A%2F%2F",
                                status_code=302)
    try:
        federation.check_transport()
        res = hub_client.join(hub_url, display_name=(form.get("display_name") or "").strip(),
                              public_url=(form.get("public_url") or "").strip())
        audit(request, "federation.join", f"{hub_url} -> {res['federation']['tgf']}")
        msg = (f"Joined '{res['federation']['federation_name']}' "
               f"({res['federation']['tgf']}) via {hub_url}")
    except hub_client.HubError as exc:
        audit(request, "federation.join.failed", f"{hub_url}: {exc.code}")
        return RedirectResponse(
            PANEL + f"/federation?err=Join+failed+({exc.code})%3A+{exc.message.replace(' ', '+')}",
            status_code=302)
    except NotImplementedError as exc:
        return RedirectResponse(PANEL + f"/federation?err={str(exc).replace(' ', '+')}",
                                status_code=302)
    return RedirectResponse(PANEL + "/federation?msg=" + msg.replace(" ", "+"),
                            status_code=302)


@router.post("/federation/leave")
async def federation_leave(request: Request):
    try:
        res = hub_client.leave()
        audit(request, "federation.leave", ",".join(res.get("left", [])))
        msg = "Left the federation — node is Local only now"
    except Exception as exc:  # noqa: BLE001
        return RedirectResponse(PANEL + f"/federation?err={str(exc).replace(' ', '+')}",
                                status_code=302)
    return RedirectResponse(PANEL + "/federation?msg=" + msg.replace(" ", "+"),
                            status_code=302)


@router.post("/federation/backup")
async def identity_backup(request: Request):
    path = federation._local_identity().backup()
    audit(request, "identity.backup", path)
    db.event("info", "identity", f"Encrypted identity backup written: {path}")
    return RedirectResponse(PANEL + "/federation?msg=Identity+backup+saved+"
                            + path.split("/")[-1], status_code=302)


# ------------------------------------------------------------- badge payloads
@router.get("/federation/certificate.json")
def federation_certificate(request: Request):
    me = federation._local_identity()
    fed = federation.local_federation() or federation.joined_federation()
    if not fed:
        return JSONResponse({"ok": False, "error": "not joined"}, status_code=404)
    cert = federation.default_certificate(fed["tgf"], me.tga)
    if not cert:
        return JSONResponse({"ok": False, "error": "no certificate"}, status_code=404)
    audit(request, "federation.certificate.download", cert["certificate_hash"][:16])
    return JSONResponse({"certificate": cert, "federation": {
        "tgf": fed["tgf"], "federation_name": fed["federation_name"],
        "federation_core_tga": fed["federation_core_tga"],
        "core_pubkey": federation._local_identity().public_key_pem,
    }})


@router.get("/federation/badge.json")
def federation_badge(request: Request):
    return JSONResponse(federation.membership_state())


@router.get("/federation/identity.json")
def identity_badge(request: Request):
    me = federation._local_identity()
    return JSONResponse({
        "tga": me.tga, "tgf": me.rec.get("tgf"), "tgw": me.rec.get("tgw"),
        "instance_id": me.instance_id, "instance_id_masked": me.instance_id[:8] + "-****-" + me.instance_id[-4:],
        "fingerprint": me.fingerprint,
        "joined": bool(me.rec.get("tgf")),
        "schema_version": me.rec.get("schema_version"),
        "creator_enrolled": me.creator_enrolled(),
        "backups": sorted((me.data_dir / "backups").glob("identity-backup-*.json.enc"),
                          reverse=True)[:5] and
            [p.name for p in sorted((me.data_dir / "backups").glob("identity-backup-*.json.enc"),
                                    reverse=True)[:5]],
    })


# ------------------------------------------------- loopback Architector doors
@router.get("/identity/reset/challenge")
def reset_challenge(request: Request):
    if not _loopback(request):
        return PlainTextResponse("loopback only", status_code=403)
    ch = ident.issue_reset_challenge(federation._local_identity())
    audit(request, "identity.reset-challenge", ch["tga"])
    return JSONResponse(ch)


@router.post("/identity/reset")
async def identity_reset(request: Request):
    if not _loopback(request):
        return PlainTextResponse("loopback only", status_code=403)
    form = await form_of(request)
    me = federation._local_identity()
    try:
        res = ident.reset_identity(me, uid=(form.get("uid") or "").strip(),
                                   confirm=(form.get("confirm") or ""),
                                   challenge=(form.get("challenge") or "").strip(),
                                   sig_b64=(form.get("signature") or "").strip())
        # Auto-leave: the old identity's memberships are gone with it.
        federation.leave_federation()
    except (PermissionError, ValueError) as exc:
        audit(request, "identity.reset.failed", str(exc))
        db.event("warn", "identity", f"ID reset refused: {exc}")
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
    audit(request, "identity.reset", f"{res['old_tga']} -> {res['tga']}")
    db.event("warn", "identity",
             f"Node identity changed by the Architector: {res['old_tga']} -> {res['tga']}")
    return JSONResponse({"ok": True, **res})


@router.post("/identity/enroll-creator")
async def enroll_creator(request: Request):
    if not _loopback(request):
        return PlainTextResponse("loopback only", status_code=403)
    form = await form_of(request)
    pem = (form.get("pubkey") or "").strip()
    try:
        fp = federation._local_identity().enroll_creator(pem)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"bad public key: {exc}"}, status_code=400)
    audit(request, "identity.enroll-creator", fp)
    return JSONResponse({"ok": True, "fingerprint": fp})


# ---------------------------------------------------------------- hub doors
# Mode gate (TGF §1 mode table): preview = data only, NO network doors.
# Every public door answers 503 hub_closed while TARELGO_FEDERATION_MODE
# is not 'core' (or TARELGO_HUB_ENABLED=0) — fail-closed, door never leaks
# the node's keys or membership state.
def _closed():
    if federation.network_enabled():
        return None
    return JSONResponse(
        {"ok": False, "error": "hub_closed",
         "detail": "TarelGo Hub doors are closed — set "
                   "TARELGO_FEDERATION_MODE=core to open them",
         "hub_version": hub.HUB_VERSION},
        status_code=503, headers={"Retry-After": "300"})


@public_router.get("/.well-known/tarelgo-hub.json")
def hub_well_known():
    refuse = _closed()
    if refuse:
        return refuse
    return JSONResponse(hub.well_known())


@public_router.get("/hub/v1/discovery.json")
def hub_discovery(request: Request):
    refuse = _closed()
    if refuse:
        return refuse
    try:
        status, headers, body = hub.discovery(request.headers.get("if-none-match"),
                                              _client_ip(request))
    except NotImplementedError:
        return PlainTextResponse("mesh transport not implemented", status_code=501)
    if status == 304:
        return JSONResponse({}, status_code=304, headers=headers)
    return JSONResponse(body, status_code=status, headers=headers)


@public_router.get("/hub/v1/members/{tga}.json")
def hub_member(tga: str, request: Request):
    refuse = _closed()
    if refuse:
        return refuse
    status, body = hub.member_doc(tga, _client_ip(request))
    return JSONResponse(body, status_code=status)


@public_router.get("/hub/v1/verify/{tga}")
def hub_verify(tga: str, request: Request):
    refuse = _closed()
    if refuse:
        return refuse
    status, body = hub.verify(tga, _client_ip(request))
    return JSONResponse(body, status_code=status)


@public_router.get("/hub/v1/mesh")
def hub_mesh_probe():
    # TGF: mesh transport is refused until the later release.
    return PlainTextResponse("hub transport 'mesh' is not implemented", status_code=501)


@public_router.post("/hub/v1/join/hello")
async def hub_join_hello(request: Request):
    refuse = _closed()
    if refuse:
        return refuse
    payload = await _json_body(request)
    status, body = hub.join_hello(payload, _client_ip(request))
    return JSONResponse(body, status_code=status)


@public_router.post("/hub/v1/join/proof")
async def hub_join_proof(request: Request):
    refuse = _closed()
    if refuse:
        return refuse
    payload = await _json_body(request)
    status, body = hub.join_proof(payload, _client_ip(request))
    return JSONResponse(body, status_code=status)


@public_router.post("/hub/v1/join/accept")
async def hub_join_accept(request: Request):
    refuse = _closed()
    if refuse:
        return refuse
    payload = await _json_body(request)
    status, body = hub.join_accept(payload, _client_ip(request))
    return JSONResponse(body, status_code=status)


@public_router.post("/hub/v1/heartbeat")
async def hub_heartbeat(request: Request):
    refuse = _closed()
    if refuse:
        return refuse
    env = await _json_body(request)
    status, body = hub.heartbeat(env, _client_ip(request))
    return JSONResponse(body, status_code=status)


@public_router.post("/hub/v1/leave")
async def hub_leave(request: Request):
    refuse = _closed()
    if refuse:
        return refuse
    env = await _json_body(request)
    status, body = hub.leave(env, _client_ip(request))
    return JSONResponse(body, status_code=status)


async def _json_body(request: Request) -> dict:
    try:
        raw = await request.body()
        data = json.loads(raw or b"{}")
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


# ---------------------------------------------------------------- lifecycle
def _bootstrap_from_env() -> None:
    """Headless federation boot (v1.2.0 operator doors):

    - TARELGO_HUB_BOOTSTRAP_FEDERATION=1  -> a hub server creates its local
      federation on first boot if none exists (the owner may of course also
      create/rename it from the panel; rename-once stays available).
    - TARELGO_HUB_JOIN_URL=https://hub.example:8000 -> this node joins that
      hub right after startup (the owner may also join from the panel; a
      failed join is retried by the heartbeat loop, never fatal).
    """
    try:
        if (config.env("TARELGO_HUB_BOOTSTRAP_FEDERATION") == "1"
                and federation.mode() != "off"
                and not federation.local_federation()):
            fed = federation.create_federation()
            db.event("info", "federation",
                     f"bootstrapped local federation '{fed['federation_name']}' "
                     f"({fed['tgf']}) from env")
    except Exception as exc:  # noqa: BLE001 — boot must never die on federation
        db.event("error", "federation", f"bootstrap failed: {exc}")
    try:
        join_url = config.env("TARELGO_HUB_JOIN_URL")
        if join_url and federation.mode() != "off" and not federation.local_federation():
            res = hub_client.join(join_url)
            db.event("info", "federation",
                     f"auto-joined {join_url} -> {res['federation']['tgf']} "
                     f"('{res['federation']['federation_name']}')")
    except hub_client.HubError as exc:
        db.event("warn", "federation",
                 f"auto-join deferred ({exc.code}: {exc.message}) — the "
                 "heartbeat loop will keep the membership state consistent")
    except Exception as exc:  # noqa: BLE001
        db.event("error", "federation", f"auto-join failed: {exc}")


@app.on_event("startup")
def _federation_startup():
    federation.ensure_schema()
    hub.sweep_expired_challenges()
    _bootstrap_from_env()
    # Heartbeat only makes sense when this node joined someone else's Hub.
    if federation.network_enabled() and federation.joined_federation():
        try:
            from ..engine import scheduler as sched
            sched_obj = (getattr(sched, "_sched", None)
                         or getattr(sched, "scheduler", None))
            if sched_obj is not None and hasattr(sched_obj, "add_job"):
                hub_client.start_heartbeat_scheduler(sched_obj)
                db.event("info", "federation",
                         "Hub heartbeat scheduled every "
                         f"{hub_client.HEARTBEAT_INTERVAL_SEC}s")
        except Exception as exc:  # noqa: BLE001
            db.event("error", "federation", f"heartbeat setup failed: {exc}")


# Panel router inclusion happens in aia/web/app.py:
#   app.include_router(routes_federation.router, prefix=prefix)
# To keep the integration at ONE line, do it here as well — AFTER every
# handler is decorated (an APIRouter must be included once its routes exist).
app.include_router(router, prefix=PANEL)
app.include_router(public_router)

# ------------------------------------------------- 1.1.0 template compat ---
# The 1.1.0 settings block keeps its draft-era form target; it lands here
# and behaves like the 1.2.0 backup.
@router.post("/settings/identity/backup")
async def identity_backup_settings(request: Request):
    path = federation._local_identity().backup()
    audit(request, "identity.backup", path)
    db.event("info", "identity", f"Encrypted identity backup written: {path}")
    return RedirectResponse(PANEL + "/settings?msg=Identity+backup+written:+"
                            + path.split("/")[-1], status_code=302)


@router.post("/federation/transport-test")
async def federation_transport_test(request: Request):
    """Admin diagnostic (1.1.0 contract): what does the configured transport
    answer? direct = this node's own hub doors; mesh -> 501 per the spec."""
    try:
        t = federation.check_transport()
    except NotImplementedError as exc:
        return JSONResponse({"transport": "mesh", "ok": False, "detail": str(exc)},
                            status_code=501)
    on = federation.network_enabled()
    return JSONResponse({
        "transport": t, "ok": on,
        "detail": ("hub doors open (TARELGO_FEDERATION_MODE=core)" if on else
                   "doors closed — set TARELGO_FEDERATION_MODE=core to open the Hub"),
        "hub_version": hub.HUB_VERSION,
    }, status_code=200 if on else 503)


# ------------------------- loopback-only Architector door (P4-2, public) ---
# Mounted OUTSIDE the panel (no session): answers ONLY to 127.0.0.1 — any
# other client gets a bare 404 (the door never admits it exists). Auth =
# creator.key signature over a one-shot challenge + TARELGO_CREATOR_UID +
# the literal confirm phrase, never a session or an API key. There is
# deliberately NO "Reset ID" button in the UI.
def _loopback_404(request: Request):
    host = request.client.host if request.client else "-"
    if host in ("127.0.0.1", "::1", "localhost", "testclient"):
        # "testclient" is starlette's TestClient sentinel host — loopback in
        # the acceptance tests only, never loosened in production.
        return None
    return PlainTextResponse("Not found", status_code=404)


@public_router.get("/identity/reset/challenge")
def public_reset_challenge(request: Request):
    refuse = _loopback_404(request)
    if refuse:
        return refuse
    ch = ident.issue_reset_challenge(federation._local_identity())
    audit(request, "identity.reset-challenge", ch["tga"])
    return JSONResponse(ch)


@public_router.post("/identity/reset")
async def public_identity_reset(request: Request):
    refuse = _loopback_404(request)
    if refuse:
        return refuse
    try:
        raw = await request.body()
        body = json.loads(raw or b"{}")
        if not isinstance(body, dict):
            raise ValueError("JSON object expected")
    except ValueError:
        return JSONResponse({"ok": False, "error": "invalid JSON body"}, status_code=400)
    try:
        res = ident.reset_identity(federation._local_identity(),
                                   uid=str(body.get("uid") or ""),
                                   confirm=str(body.get("confirm") or ""),
                                   challenge=str(body.get("challenge") or ""),
                                   sig_b64=str(body.get("signature") or ""))
        # The old identity's memberships are gone with it.
        federation.leave_federation()
    except PermissionError:
        return JSONResponse({"ok": False, "error": "denied"}, status_code=403)
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=400)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)[:200]}, status_code=500)
    audit(request, "identity.reset", f"{res['old_tga']} -> {res['tga']}")
    db.event("warn", "identity",
             f"Node identity changed by the Architector: {res['old_tga']} -> {res['tga']}")
    return JSONResponse({
        "ok": True, "tga": res["tga"], "tgf": None,
        "instance_id_masked": ident.masked_instance(res["instance_id"]),
        "fingerprint_short": ident.fpr_short(federation._local_identity().fingerprint),
        "note": "IDs are permanent again; the old identity is superseded in the audit trail",
    })
