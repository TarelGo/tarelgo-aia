"""issuer/main.py — Temple Issuer, the single source of truth for NULL1.

A tiny FastAPI service (target ~20-30 MB RAM): SQLite registry + flat
single-line logs + Bearer-key auth + full audit. Every POST is idempotent
where the spec demands it; nothing is ever issued twice.

Endpoints (all JSON, key-authed unless noted):
  POST /issue    {agent_id?, class, owner_null1?, workspace?, tga?, issuer}
                 -> {sigil, serial, created}   (idempotent by issuer|
                    workspace|agent_id — same params, same sigil)
  POST /resolve  {agent_id, workspace?} -> {sigil}
  POST /lookup   {sigil} -> the full card
  POST /validate {sigil} -> {valid, reason} (format + check + existence)
  GET  /stats    counts (by class / workspace / issuer)
  GET  /health   liveness, no key needed
  GET  /audit    the audit tail (key-authed)

Security posture (spec 2.5): internal-network only (never expose to the
internet; Nest and instances reach it over loopback), Bearer API key,
audit on every mutation, and NO secrets stored — keys live in the env
of the caller, never in the registry.
"""
import hmac as _hmac
import json
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import db as dbmod
from . import null1
from .logutil import ev, new_req, setup_logger

DEFAULT_CLASSES = ("CORE", "PLUGIN", "OTHER",       # the Nest spec set
                   "PRM", "HNT", "ADV", "EXT", "SQD", "TRL")  # temple breeds
MAX_BODY = 4096


class IssuerAuthError(Exception):
    pass


def create_app(db_path="./data/issuer.db", api_key=None, log_file=None,
               log_level="INFO", allowed_classes=None):
    if not api_key:
        raise SystemExit(
            "ISSUER_API_KEY is not set — refusing to boot (fail-closed: "
            "an unauthenticated registry would be a global spoofing hole)")
    log = setup_logger("issuer", log_file=log_file, level=log_level)
    classes = tuple(allowed_classes or DEFAULT_CLASSES)
    db = dbmod.IssuerDB(db_path)
    app = FastAPI(title="TarelGo Temple Issuer", docs_url=None,
                  redoc_url=None, openapi_url=None)
    state = {"key": api_key, "classes": classes, "db": db, "log": log}

    def _log(level, event, req, dur_ms=None, **fields):
        ev(log, level, event, dur_ms=dur_ms, req=req, **fields)

    def _check(request: Request, req):
        got = (request.headers.get("authorization") or "").strip()
        if got.lower().startswith("bearer "):
            got = got[7:].strip()
        if not _hmac.compare_digest(str(got), str(state["key"])):
            _log("warn", "auth_rejected", req, ip=_client_ip(request))
            raise IssuerAuthError("bad key")

    async def _body(request: Request):
        try:
            data = json.loads((await request.body())[:MAX_BODY] or b"{}")
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _client_ip(request: Request):
        return request.client.host if request.client else "-"

    def _err(status, code, req, **fields):
        _log("warn", "error", req, code=code, **fields)
        return JSONResponse({"ok": False, "error": code}, status_code=status)

    # ------------------------------------------------------------ routes
    @app.get("/health")
    def health():
        return {"ok": True, "service": "temple-issuer", "version": "1.0.0"}

    @app.post("/issue")
    async def issue(request: Request):
        t0, req = time.time(), new_req()
        try:
            _check(request, req)
        except IssuerAuthError:
            return _err(401, "bad key", req)
        body = await _body(request)
        cls = str(body.get("class") or "").strip().upper()
        issuer = str(body.get("issuer") or "").strip().lower()
        agent_id = str(body.get("agent_id") or "").strip() or ""
        workspace = str(body.get("workspace") or "").strip().lower() or ""
        owner = str(body.get("owner_null1") or "").strip().upper() or None
        tga = str(body.get("tga") or "").strip() or None
        if not issuer:
            return _err(400, "issuer is required (nest | temple:<slug> | core)",
                        req)
        if not cls:
            return _err(400, "class is required", req)
        if cls not in state["classes"]:
            return _err(400, "class must be one of: %s"
                        % ", ".join(state["classes"]), req)
        key = dbmod.idem_key(issuer, workspace, agent_id)
        row = state["db"].find_by_idem(key)
        if row:  # idempotent replay — the SAME sigil, never a second one
            state["db"].audit("sigil_issued", actor=issuer, sigil=row["sigil"],
                              details={"replayed": True, "agent_id": agent_id,
                                       "workspace": workspace})
            _log("info", "sigil_issued", req, replayed=True,
                 sigil=row["sigil"], class_=cls, workspace=workspace or None,
                 dur_ms=(time.time() - t0) * 1000)
            return {"sigil": row["sigil"], "serial": row["serial"],
                    "created": False, "class": row["class"]}
        for _attempt in range(4):
            serial = null1.new_serial()
            sigil = null1.format_sigil(serial, null1.check_value(serial))
            try:
                state["db"].insert_sigil(sigil, serial, cls, issuer, agent_id,
                                         owner, workspace, tga, key)
                fresh = state["db"].find_by_idem(key)
                if fresh:  # we won the race or inserted cleanly
                    state["db"].audit("sigil_issued", actor=issuer,
                                      sigil=sigil,
                                      details={"agent_id": agent_id,
                                               "workspace": workspace,
                                               "class": cls})
                    _log("info", "sigil_issued", req, replayed=False,
                         sigil=sigil, class_=cls,
                         workspace=workspace or None,
                         dur_ms=(time.time() - t0) * 1000)
                    return {"sigil": fresh["sigil"], "serial": fresh["serial"],
                            "created": True, "class": cls}
            except Exception as exc:  # pragma: no cover - defensive
                _log("warn", "issue_retry", req, attempt=_attempt,
                     err=str(exc)[:120])
        return _err(500, "NULL1 collision after 4 attempts", req)

    @app.post("/resolve")
    async def resolve(request: Request):
        t0, req = time.time(), new_req()
        try:
            _check(request, req)
        except IssuerAuthError:
            return _err(401, "bad key", req)
        body = await _body(request)
        agent_id = str(body.get("agent_id") or "").strip()
        workspace = str(body.get("workspace") or "").strip().lower()
        if not agent_id:
            return _err(400, "agent_id is required", req)
        row = state["db"].find_by_agent(agent_id, workspace)
        if not row:
            state["db"].audit("sigil_resolved", actor="resolve-miss",
                              details={"agent_id": agent_id,
                                       "workspace": workspace})
            return _err(404, "no sigil for this agent_id/workspace", req,
                        agent_id=agent_id)
        state["db"].audit("sigil_resolved", actor="resolve", sigil=row["sigil"],
                          details={"agent_id": agent_id,
                                   "workspace": workspace})
        _log("info", "sigil_resolved", req, sigil=row["sigil"],
             agent_id=agent_id, workspace=workspace or None,
             dur_ms=(time.time() - t0) * 1000)
        return {"sigil": row["sigil"], "class": row["class"],
                "workspace": row["workspace"] or None, "tga": row["tga"] or None}

    @app.post("/lookup")
    async def lookup(request: Request):
        t0, req = time.time(), new_req()
        try:
            _check(request, req)
        except IssuerAuthError:
            return _err(401, "bad key", req)
        body = await _body(request)
        sigil = str(body.get("sigil") or "").strip().upper()
        ok, reason, _serial = null1.validate(sigil)
        if not ok:
            return _err(400, reason, req)
        row = state["db"].find_by_sigil(sigil)
        state["db"].audit("sigil_lookup", actor="lookup", sigil=sigil,
                          details={"found": bool(row)})
        if not row:
            return _err(404, "unknown sigil", req, sigil=sigil)
        _log("info", "sigil_lookup", req, sigil=sigil,
             dur_ms=(time.time() - t0) * 1000)
        return {"sigil": row["sigil"], "serial": row["serial"],
                "class": row["class"], "issuer": row["issuer"],
                "agent_id": row["agent_id"] or None,
                "owner_null1": row["owner_null1"] or None,
                "workspace": row["workspace"] or None,
                "tga": row["tga"] or None, "created_at": row["created_at"],
                "active": bool(row["active"])}

    @app.post("/validate")
    async def validate(request: Request):
        req = new_req()
        try:
            _check(request, req)
        except IssuerAuthError:
            return _err(401, "bad key", req)
        body = await _body(request)
        sigil = str(body.get("sigil") or "").strip().upper()
        ok, reason, _serial = null1.validate(sigil)
        exists = False
        if ok:
            row = state["db"].find_by_sigil(sigil)
            exists = bool(row)
            if not row:
                ok, reason = False, "well-formed but not registered"
            elif not row["active"]:
                ok, reason = False, "revoked (active=0)"
        return {"valid": bool(ok), "reason": reason, "exists": exists}

    @app.get("/stats")
    async def stats(request: Request):
        req = new_req()
        try:
            _check(request, req)
        except IssuerAuthError:
            return _err(401, "bad key", req)
        return state["db"].counts()

    @app.get("/audit")
    async def audit_tail(request: Request):
        req = new_req()
        try:
            _check(request, req)
        except IssuerAuthError:
            return _err(401, "bad key", req)
        limit = int(request.query_params.get("limit") or 100)
        action = request.query_params.get("action") or None
        rows = state["db"].audit_tail(limit=min(max(limit, 1), 500),
                                      action=action)
        return {"items": [dict(r) for r in rows]}

    return app
