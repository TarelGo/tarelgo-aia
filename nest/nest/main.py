"""nest/main.py — the control plane (spec 3.9): auth, invites (QR + link),
instances, SSO JWT, limits, audit, backup, dashboard UI.

Design notes:
- sessions are opaque tokens (TTL sliding), CSRF-bound to the session;
- POST /instances/:slug/open issues a SELF-CONTAINED SSO JWT (HS256,
  60 s, one-time jti) and redirects to <slug>.<domain>/sso?token=...;
- GET /sso is served by Nest THROUGH the proxy on the instance
  subdomain: Nest verifies its own signature, burns the jti (replay
  never lands twice), audits the landing, and (when the instance's
  sso-gate ingest URL is configured) hands the token to the instance
  for the in-instance audit trail;
- the ISSUER client is injectable so tests run the real issuer app
  in-process without sockets.
"""
import hmac as _hmac
import json
import os
import time
import urllib.parse

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, \
    RedirectResponse

from . import backup as backupmod
from . import proxy as proxymod
from . import security as sec
from .instances import InstanceManager, InstanceError
from .issuer_client import IssuerClient, IssuerError
from .logutil import ev, new_req, setup_logger
from . import ui

VERSION = "1.1.0"


def create_app(cfg=None, issuer=None, log=None):
    from .config import Config
    from .db import NestDB
    cfg = cfg or Config(os.environ.get("NEST_CONFIG"))
    log = log or setup_logger("nest", log_file=str(cfg.log_file),
                              level=str(cfg.log_level))
    db = NestDB(str(cfg.db_path))
    mgr = InstanceManager(cfg, db, log)
    issuer = issuer or IssuerClient(cfg.issuer_url, cfg.issuer_key)
    app = FastAPI(title="TarelGo Nest", docs_url=None, redoc_url=None,
                  openapi_url=None)
    if cfg.sso_key and len(str(cfg.sso_key)) < 24:
        ev(log, "warn", "weak_sso_key", hint="NEST_SSO_KEY should be >= 32 hex")
    if not cfg.sso_key:
        # ephemeral fallback: SSO still works but is re-keyed per restart
        cfg._v["sso_key"] = os.urandom(32).hex()
        ev(log, "warn", "sso_key_ephemeral",
           hint="set NEST_SSO_KEY for stable SSO across restarts")

    # ------------------------------------------------------------ helpers
    def _ip(request):
        return request.client.host if request.client else "-"

    def _svg_response(data):
        from fastapi.responses import Response
        return Response(content=data, media_type="image/svg+xml")

    def _now():
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def _audit(action, actor="", ip="", target="", **details):
        db.audit(action, actor=actor, ip=ip, target=target, details=details)
        ev(log, "info", action, actor=actor, ip=ip, target=target or None,
           **details)

    def _session_login(request):
        """Login row for the opaque session cookie; slides the TTL."""
        token = request.cookies.get(sec.SESSION_COOKIE, "")
        if not token:
            return None, None
        row = db.q("SELECT * FROM sessions WHERE token=?", (token,), "one")
        if not row:
            return None, token
        import datetime
        try:
            exp = datetime.datetime.fromisoformat(str(row["expires_at"]))
        except ValueError:
            return None, token
        if exp.timestamp() < time.time():
            db.exec("DELETE FROM sessions WHERE token=?", (token,))
            return None, token
        ttl_min = int(cfg.session_ttl_min)
        db.exec("UPDATE sessions SET expires_at=? WHERE token=?",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ",
                               time.gmtime(time.time() + ttl_min * 60)),
                 token))
        login = db.q("SELECT * FROM logins WHERE id=? AND active=1",
                     (row["login_id"],), "one")
        if not login:
            return None, token
        return {"login": login, "csrf": row["csrf"],
                "expires_at": row["expires_at"]}, token

    def _me(request):
        sess, _token = _session_login(request)
        return sess

    async def _json(request):
        try:
            data = json.loads((await request.body())[:16384] or b"{}")
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    OPEN_ROUTES = {"/auth/login", "/auth/magic/verify", "/setup", "/health",
                   "/sso", "/sso/check"}
    PUBLIC_PREFIXES = ("/invites/", "/static/")

    @app.middleware("http")
    async def _gate(request: Request, call_next):
        path = request.url.path.rstrip("/")
        if (request.method in ("POST", "PUT", "DELETE")
                and path not in OPEN_ROUTES
                and not path.startswith(PUBLIC_PREFIXES)):
            sess = _me(request)
            if not sess:
                return JSONResponse({"ok": False, "error": "no session"},
                                    status_code=401)
            sent = request.headers.get(sec.CSRF_HEADER, "")
            if not _hmac.compare_digest(sent, sess["csrf"]):
                return JSONResponse({"ok": False, "error": "bad csrf"},
                                    status_code=403)
        return await call_next(request)

    def _require(request, admin=False):
        sess = _me(request)
        if not sess:
            return None, JSONResponse({"ok": False, "error": "no session"},
                                      status_code=401)
        if admin and not sess["login"]["is_admin"]:
            return None, JSONResponse({"ok": False, "error": "admin only"},
                                      status_code=403)
        return sess, None

    def _owns(sess, row):
        return bool(sess["login"]["is_admin"]) or \
            int(row["login_id"]) == int(sess["login"]["id"])

    # ------------------------------------------- access modes (no domains)
    # "port" mode answers the spec add-on: several logins, each reaching its
    # instance admin panel on its OWN port of the SAME local IP — perfect
    # for SSH port forwarding, zero domains/subdomains involved.
    def _access_mode():
        return str(getattr(cfg, "access_mode", "subdomain") or "subdomain")

    def _bind_ip():
        return str(getattr(cfg, "bind_ip", "127.0.0.1") or "127.0.0.1")

    def _port_url(row, path=""):
        return "http://%s:%d%s" % (_bind_ip(), int(row["port"]), path)

    def _sub_url(slug, path=""):
        return "https://%s.%s%s" % (slug, cfg.instances_domain, path)

    def _panel_deep_url(row):
        """Direct panel link (port mode): bind_ip:port + the hidden path
        the owner chose on the invite (read back from the instance .env)."""
        ap = (mgr.admin_path(row["slug"]) or "").strip("/")
        return _port_url(row, "/%s/" % ap if ap else "/")

    # -------------------------------------------------------------- boot
    @app.on_event("startup")
    def _boot():
        synced = mgr.autodiscover()
        ev(log, "info", "nest_boot", version=VERSION, dry_run=mgr.dry,
           instances_synced=synced)

    @app.get("/health")
    def health():
        return {"ok": True, "service": "nest", "version": VERSION}

    # -------------------------------------------------------------- setup
    @app.get("/")
    def root(request: Request):
        if db.q("SELECT COUNT(*) n FROM logins", mode="one")["n"] == 0:
            return HTMLResponse(ui.setup_page())
        sess = _me(request)
        if sess:
            return RedirectResponse("/panel", status_code=302)
        return HTMLResponse(ui.login_page())

    @app.post("/setup")
    async def setup(request: Request):
        ip = _ip(request)
        if db.q("SELECT COUNT(*) n FROM logins", mode="one")["n"] > 0:
            return JSONResponse({"ok": False, "error": "already set up"},
                                status_code=403)
        body = await _json(request)
        login = str(body.get("login") or "").strip().lower()
        password = str(body.get("password") or "")
        ok, why = sec.valid_slug(login)
        if not ok:
            return JSONResponse({"ok": False, "error": why}, status_code=400)
        if len(password) < 10:
            return JSONResponse(
                {"ok": False, "error": "password must be >= 10 chars"},
                status_code=400)
        try:
            null1, _serial, _created = issuer.issue(
                issuer="nest", cls="CORE", agent_id="owner", workspace=login)
        except IssuerError as exc:
            _audit("setup_failed", actor=login, ip=ip, reason=str(exc)[:160])
            return JSONResponse(
                {"ok": False, "error": "issuer unavailable"},
                status_code=503)
        db.exec("INSERT INTO logins (login, slug, password_hash, null1,"
                " role, is_admin, created_at, active) VALUES (?,?,?,?,"
                "'owner',1,?,1)",
                (login, login, sec.hash_password(password), null1, _now()))
        _audit("login_created", actor=login, ip=ip, admin=True, null1=null1,
               source="setup")
        return JSONResponse({"ok": True, "login": login, "null1": null1})

    # ---------------------------------------------------------------- auth
    @app.post("/auth/login")
    async def auth_login(request: Request):
        t0, ip = time.time(), _ip(request)
        allowed, left = db.throttle("ip:%s" % ip, 5, 60, 60)
        if not allowed:
            _audit("login_rate_limited", ip=ip, retry_sec=left)
            return JSONResponse(
                {"ok": False, "error": "too many attempts, retry in %ds"
                 % left}, status_code=429)
        body = await _json(request)
        login = str(body.get("login") or "").strip().lower()
        password = str(body.get("password") or "")
        allowed, left = db.throttle("login:%s" % login, 10, 900, 900)
        if not allowed:
            _audit("login_locked", ip=ip, actor=login, retry_sec=left)
            return JSONResponse(
                {"ok": False, "error": "locked for %ds" % left},
                status_code=429)
        row = db.q("SELECT * FROM logins WHERE login=? AND active=1",
                   (login,), "one")
        if not row or not sec.verify_password(row["password_hash"], password):
            db.throttle_fail("login:%s" % login, 10, 900, 900)
            db.throttle_fail("ip:%s" % ip, 5, 60, 60)   # 5/min per IP (spec 3.6)
            _audit("login_fail", actor=login, ip=ip)
            return JSONResponse({"ok": False, "error": "bad login/password"},
                                status_code=401)
        db.throttle_ok("login:%s" % login)
        db.throttle_ok("ip:%s" % ip)
        token = sec.new_session_token()
        csrf = sec.new_csrf()
        ttl_min = int(cfg.session_ttl_min)
        db.exec("INSERT INTO sessions (token, login_id, csrf, created_at,"
                " expires_at) VALUES (?,?,?,?,?)",
                (token, row["id"], csrf, _now(),
                 time.strftime("%Y-%m-%dT%H:%M:%SZ",
                               time.gmtime(time.time() + ttl_min * 60))))
        _audit("login_ok", actor=login, ip=ip,
               must_change=bool(row["must_change"]))
        resp = JSONResponse({"ok": True, "must_change": bool(row["must_change"]),
                             "login": login, "null1": row["null1"]})
        resp.set_cookie(sec.SESSION_COOKIE, token,
                        max_age=ttl_min * 60, httponly=True,
                        samesite="lax", secure=bool(cfg.cookie_secure),
                        domain=str(cfg.cookie_domain) or None)
        return resp

    @app.post("/auth/logout")
    async def auth_logout(request: Request):
        sess, token = _session_login(request)
        if token:
            db.exec("DELETE FROM sessions WHERE token=?", (token,))
        if sess:
            _audit("logout", actor=sess["login"]["login"], ip=_ip(request))
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(sec.SESSION_COOKIE)
        return resp

    @app.post("/auth/magic")
    async def auth_magic(request: Request):
        sess, err = _require(request)
        if err:
            return err
        body = await _json(request)
        login = str(body.get("login") or "").strip().lower()
        row = db.q("SELECT * FROM logins WHERE login=? AND active=1",
                   (login,), "one")
        if not row:
            return JSONResponse({"ok": False, "error": "unknown login"},
                                status_code=404)
        token = sec.new_token()
        ttl = int(cfg.magic_ttl_min)
        db.exec("INSERT INTO magic_links (token, login_id, purpose,"
                " ttl_minutes, created_at) VALUES (?,?, 'login', ?, ?)",
                (token, row["id"], ttl, _now()))
        _audit("magic_created", actor=sess["login"]["login"],
               ip=_ip(request), target=login, ttl_min=ttl)
        return {"ok": True,
                "link": "/auth/magic/verify?token=%s" % urllib.parse.quote(token),
                "ttl_min": ttl}

    def _magic_session(token, purpose):
        row = db.q("SELECT * FROM magic_links WHERE token=? AND used_at IS"
                   " NULL", (token,), "one")
        if not row:
            return None, "unknown or already used"
        import datetime
        created = datetime.datetime.fromisoformat(str(row["created_at"]))
        if time.time() - created.timestamp() > int(row["ttl_minutes"]) * 60:
            return None, "expired"
        if str(row["purpose"]) != purpose:
            return None, "wrong purpose"
        db.exec("UPDATE magic_links SET used_at=? WHERE token=?",
                (_now(), token))
        login = db.q("SELECT * FROM logins WHERE id=? AND active=1",
                     (row["login_id"],), "one")
        return login, None

    def _issue_session(login_id):
        token = sec.new_session_token()
        csrf = sec.new_csrf()
        ttl_min = int(cfg.session_ttl_min)
        db.exec("INSERT INTO sessions (token, login_id, csrf, created_at,"
                " expires_at) VALUES (?,?,?,?,?)",
                (token, login_id, csrf, _now(),
                 time.strftime("%Y-%m-%dT%H:%M:%SZ",
                               time.gmtime(time.time() + ttl_min * 60))))
        return token, ttl_min

    @app.post("/auth/magic/verify")
    async def magic_verify_json(request: Request):
        body = await _json(request)
        login, err = _magic_session(str(body.get("token") or ""), "login")
        if err:
            _audit("magic_fail", ip=_ip(request), reason=err)
            return JSONResponse({"ok": False, "error": err}, status_code=401)
        token, ttl = _issue_session(login["id"])
        _audit("login_ok", actor=login["login"], ip=_ip(request),
               via="magic")
        resp = JSONResponse({"ok": True, "login": login["login"],
                             "must_change": bool(login["must_change"])})
        resp.set_cookie(sec.SESSION_COOKIE, token, max_age=ttl * 60,
                        httponly=True, samesite="lax",
                        secure=bool(cfg.cookie_secure),
                        domain=str(cfg.cookie_domain) or None)
        return resp

    @app.get("/auth/magic/verify")
    async def magic_verify_browser(request: Request):
        token = request.query_params.get("token") or ""
        login, err = _magic_session(token, "login")
        if err:
            _audit("magic_fail", ip=_ip(request), reason=err)
            return HTMLResponse(ui.message_page("Magic link failed", err),
                                status_code=401)
        stoken, ttl = _issue_session(login["id"])
        _audit("login_ok", actor=login["login"], ip=_ip(request),
               via="magic")
        resp = RedirectResponse("/panel", status_code=302)
        resp.set_cookie(sec.SESSION_COOKIE, stoken, max_age=ttl * 60,
                        httponly=True, samesite="lax",
                        secure=bool(cfg.cookie_secure),
                        domain=str(cfg.cookie_domain) or None)
        return resp

    @app.post("/auth/change-password")
    async def change_password(request: Request):
        sess, err = _require(request)
        if err:
            return err
        body = await _json(request)
        old = str(body.get("old") or "")
        new = str(body.get("new") or "")
        row = sess["login"]
        if not sec.verify_password(row["password_hash"], old) and \
                not int(row["must_change"]):
            return JSONResponse({"ok": False, "error": "bad old password"},
                                status_code=401)
        if len(new) < 10:
            return JSONResponse(
                {"ok": False, "error": "password must be >= 10 chars"},
                status_code=400)
        db.exec("UPDATE logins SET password_hash=?, must_change=0 WHERE id=?",
                (sec.hash_password(new), row["id"]))
        _audit("password_changed", actor=row["login"], ip=_ip(request))
        return {"ok": True}

    # ------------------------------------------------------------- invites
    @app.post("/invites")
    async def invites_create(request: Request):
        sess, err = _require(request, admin=True)
        if err:
            return err
        body = await _json(request)
        slug = str(body.get("slug") or "").strip().lower()
        cls = str(body.get("class") or "PLUGIN").strip().upper()
        ttl = int(body.get("ttl_hours") or int(cfg.invite_ttl_hours))
        ok, why = sec.valid_slug(slug)
        if not ok:
            return JSONResponse({"ok": False, "error": why}, status_code=400)
        if cls not in ("CORE", "PLUGIN", "OTHER"):
            return JSONResponse({"ok": False, "error": "class must be CORE|"
                                 "PLUGIN|OTHER"}, status_code=400)
        if db.q("SELECT 1 FROM instances WHERE slug=?", (slug,), "one") or \
                db.q("SELECT 1 FROM invites WHERE slug=? AND used_at IS NULL",
                     (slug,), "one"):
            return JSONResponse({"ok": False, "error": "slug is taken"},
                                status_code=409)
        token = sec.new_token(18)
        db.exec("INSERT INTO invites (token, slug, class, ttl_hours,"
                " created_by, created_at) VALUES (?,?,?,?,?,?)",
                (token, slug, cls, ttl, sess["login"]["id"], _now()))
        _audit("invite_created", actor=sess["login"]["login"],
               ip=_ip(request), target=slug, class_=cls, ttl_hours=ttl)
        return {"ok": True, "token": token, "slug": slug, "class": cls,
                "url": "/invites/%s" % token, "ttl_hours": ttl}

    @app.get("/invites/{token}/qr.svg")
    async def invite_qr(token: str):
        row = db.q("SELECT * FROM invites WHERE token=?", (token,), "one")
        if not row or row["used_at"]:
            return PlainTextResponse("invite not found", status_code=404)
        url = "%s://%s/invites/%s" % (
            "https", str(cfg.domain), urllib.parse.quote(token))
        import qrcode
        import qrcode.image.svg
        img = qrcode.make(url, image_factory=qrcode.image.svg.SvgPathImage,
                          box_size=14)
        from io import BytesIO
        buf = BytesIO()
        img.save(buf)
        return _svg_response(buf.getvalue())

    @app.get("/invites/{token}")
    async def invite_page(token: str):
        row = db.q("SELECT * FROM invites WHERE token=?", (token,), "one")
        if not row or row["used_at"]:
            return HTMLResponse(ui.message_page(
                "Invite invalid", "unknown, expired or already used"),
                status_code=404)
        import datetime
        created = datetime.datetime.fromisoformat(str(row["created_at"]))
        if time.time() - created.timestamp() > int(row["ttl_hours"]) * 3600:
            return HTMLResponse(ui.message_page("Invite expired",
                                                "ask the admin for a new one"),
                                status_code=404)
        return HTMLResponse(ui.invite_page(token, row["slug"], row["class"]))

    @app.post("/invites/{token}/accept")
    async def invite_accept(request: Request, token: str):
        t0, ip = time.time(), _ip(request)
        req = new_req()
        row = db.q("SELECT * FROM invites WHERE token=? AND used_at IS NULL",
                   (token,), "one")
        if not row:
            return JSONResponse({"ok": False, "error": "invite invalid"},
                                status_code=404)
        import datetime
        created = datetime.datetime.fromisoformat(str(row["created_at"]))
        if time.time() - created.timestamp() > int(row["ttl_hours"]) * 3600:
            return JSONResponse({"ok": False, "error": "invite expired"},
                                status_code=404)
        body = await _json(request)
        password = str(body.get("password") or "")
        panel_path = str(body.get("panel_path") or "").strip().lower()
        slug = str(row["slug"])
        if len(password) < 10:
            return JSONResponse(
                {"ok": False, "error": "password must be >= 10 chars"},
                status_code=400)
        ok, why = sec.valid_slug(panel_path)
        if not ok:
            return JSONResponse(
                {"ok": False, "error": "panel_path: %s" % why}, status_code=400)
        if db.q("SELECT 1 FROM logins WHERE login=?", (slug,), "one"):
            return JSONResponse({"ok": False, "error": "login exists"},
                                status_code=409)
        # 0) the HARD instance limit (spec 3.1: max 5 — refusal is explicit)
        used = db.q("SELECT COUNT(*) n FROM instances", mode="one")["n"]
        max_i = int(db.setting("max_instances", cfg.max_instances))
        if used >= max_i:
            _audit("invite_failed", actor=slug, ip=ip, reason="limit",
                   used=used, max=max_i)
            return JSONResponse(
                {"ok": False,
                 "error": "instance limit reached (%d/%d) — the Nest is "
                          "full, refusal is explicit" % (used, max_i)},
                status_code=409)
        # 1) NULL1 from the unified registry (idempotent per (issuer,ws,agent))
        try:
            null1, _serial, _created = issuer.issue(
                issuer="nest", cls=str(row["class"]), agent_id="owner",
                workspace=slug)
        except IssuerError as exc:
            _audit("invite_failed", actor=slug, ip=ip, reason=str(exc)[:160],
                   stage="issuer")
            return JSONResponse(
                {"ok": False, "error": "issuer unavailable"},
                status_code=503)
        # 2) login row
        db.exec("INSERT INTO logins (login, slug, password_hash, null1,"
                " role, is_admin, must_change, created_at, active)"
                " VALUES (?,?,?,?,'owner',0,0,?,1)",
                (slug, slug, sec.hash_password(password), null1, _now()))
        login_row = db.q("SELECT * FROM logins WHERE login=?", (slug,), "one")
        # 3) instance (systemd, .env, TGA, port) — provisioning writes the
        #    panel_path the OWNER chose (Nest never stores it afterwards)
        try:
            mgr.create(login_row, slug, class_code=str(row["class"]),
                       null1=null1, panel_path=panel_path)
        except InstanceError as exc:
            db.exec("DELETE FROM logins WHERE id=?", (login_row["id"],))
            _audit("invite_failed", actor=slug, ip=ip, reason=str(exc)[:160],
                   stage="provision")
            return JSONResponse(
                {"ok": False, "error": "invite provisioning failed"},
                status_code=500)
        db.exec("UPDATE invites SET used_at=? WHERE token=?", (_now(), token))
        rows = db.q("SELECT COUNT(*) n FROM instances", mode="one")["n"]
        _audit("invite_used", actor=slug, ip=ip, target=slug,
               null1=null1, class_=str(row["class"]))
        # the proxy fragment lands WITH the instance (spec 3.7) — port mode
        # skips subdomain fragments entirely (no domains involved)
        proxymod.write_all(cfg, log, db.q("SELECT * FROM instances"))
        inst_row = db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        port_url = _panel_deep_url(inst_row) if inst_row else \
            _port_url({"port": int(cfg.port_min)}, "/")
        ev(log, "info", "instance_ready", slug=slug,
           url="%s.%s" % (slug, cfg.instances_domain),
           access_mode=_access_mode(), dur_ms=(time.time() - t0) * 1000)
        url = port_url if _access_mode() == "port" else \
            "https://%s.%s/" % (slug, cfg.instances_domain)
        return {"ok": True, "slug": slug, "null1": null1,
                "url": url,
                "port_url": port_url,
                "subdomain_url": "https://%s.%s/" % (slug,
                                                     cfg.instances_domain),
                "access_mode": _access_mode(),
                "panel_path": "/%s/" % panel_path,
                "note": "save the panel path — Nest never stores it",
                "instances": rows}

    # ----------------------------------------------------------- instances
    def _list_instances(sess):
        if sess["login"]["is_admin"]:
            return db.q("SELECT * FROM instances ORDER BY slug")
        return db.q("SELECT * FROM instances WHERE login_id=? ORDER BY slug",
                    (sess["login"]["id"],))

    @app.get("/instances")
    async def instances_list(request: Request):
        sess, err = _require(request)
        if err:
            return err
        out = []
        for row in _list_instances(sess):
            active = mgr.is_active(row["slug"])
            out.append({"slug": row["slug"], "null1": row["null1"],
                        "tga": row["tga"] or "", "port": row["port"],
                        "status": "running" if active else "stopped",
                        "version": row["version"] or "",
                        "created_at": row["created_at"],
                        "port_url": _port_url(row, "/"),
                        "subdomain_url": _sub_url(row["slug"], "/")})
        return {"ok": True, "instances": out,
                "access_mode": _access_mode(),
                "bind_ip": _bind_ip(),
                "limit": {"used": db.q("SELECT COUNT(*) n FROM instances",
                                       mode="one")["n"],
                          "max": int(cfg.max_instances)}}

    @app.post("/instances/{slug}/start")
    async def instance_start(request: Request, slug: str):
        return await _instance_op(request, slug, "start")

    @app.post("/instances/{slug}/stop")
    async def instance_stop(request: Request, slug: str):
        return await _instance_op(request, slug, "stop")

    @app.post("/instances/{slug}/restart")
    async def instance_restart(request: Request, slug: str):
        return await _instance_op(request, slug, "restart")

    async def _instance_op(request, slug, verb):
        sess, err = _require(request)
        if err:
            return err
        row = db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row or not _owns(sess, row):
            return JSONResponse({"ok": False, "error": "not found"},
                                status_code=404)
        try:
            mgr.op(row["slug"], verb)
        except InstanceError as exc:
            _audit("instance_op_failed", actor=sess["login"]["login"],
                   ip=_ip(request), target=row["slug"], reason=str(exc)[:160])
            return JSONResponse({"ok": False, "error": "instance op failed"},
                                status_code=500)
        _audit("instance_%s" % verb, actor=sess["login"]["login"],
               ip=_ip(request), target=slug)
        now_running = mgr.is_active(row["slug"])
        return {"ok": True, "slug": slug,
                "status": "running" if now_running else "stopped"}

    @app.get("/instances/{slug}/status")
    async def instance_status(request: Request, slug: str):
        sess, err = _require(request)
        if err:
            return err
        row = db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row or not _owns(sess, row):
            return JSONResponse({"ok": False, "error": "not found"},
                                status_code=404)
        try:
            info = mgr.status(row["slug"])
        except InstanceError as exc:
            _audit("instance_status_failed", actor=sess["login"]["login"],
                   ip=_ip(request), target=row["slug"], reason=str(exc)[:160])
            return JSONResponse(
                {"ok": False, "error": "instance status failed"},
                status_code=500)
        return {"ok": True, **info}

    @app.post("/instances/{slug}/open")
    async def instance_open(request: Request, slug: str):
        """Issue the one-time SSO JWT and hand the redirect back."""
        sess, err = _require(request)
        if err:
            return err
        row = db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row or not _owns(sess, row):
            return JSONResponse({"ok": False, "error": "not found"},
                                status_code=404)
        ttl = int(cfg.sso_jwt_ttl_sec)
        payload = {"iss": "nest", "sub": sess["login"]["login"],
                   "slug": slug, "null1": row["null1"],
                   "exp": int(time.time()) + ttl, "jti": sec.new_jti()}
        token = sec.jwt_encode(payload, cfg.sso_key)
        _audit("sso_issued", actor=sess["login"]["login"], ip=_ip(request),
               target=slug, ttl_sec=ttl)
        if _access_mode() == "port":
            # No domains anywhere: the landing is Nest's OWN /sso on the
            # SAME origin the dashboard is served from (an SSH tunnel keeps
            # working — the redirect never leaves the forwarded port). The
            # slug rides as a query param (no subdomain to derive it from).
            base = str(request.base_url).rstrip("/")
            return {"ok": True,
                    "redirect": "%s/sso?token=%s&slug=%s" % (
                        base, urllib.parse.quote(token),
                        urllib.parse.quote(slug)),
                    "port_url": _panel_deep_url(row),
                    "ttl_sec": ttl}
        return {"ok": True, "redirect": "https://%s.%s/sso?token=%s" % (
            slug, cfg.instances_domain, urllib.parse.quote(token)),
            "ttl_sec": ttl}

    @app.delete("/instances/{slug}")
    async def instance_delete(request: Request, slug: str):
        sess, err = _require(request, admin=True)
        if err:
            return err
        try:
            archive = mgr.delete(slug, actor=sess["login"]["login"])
        except InstanceError as exc:
            _audit("instance_delete_failed", actor=sess["login"]["login"],
                   ip=_ip(request), target=slug, reason=str(exc)[:160])
            return JSONResponse(
                {"ok": False, "error": "instance delete failed"},
                status_code=500)
        _audit("instance_delete", actor=sess["login"]["login"],
               ip=_ip(request), target=slug, archive=archive)
        proxymod.write_all(cfg, log, db.q("SELECT * FROM instances"))
        return {"ok": True, "archive": archive}

    # -------------------------------------------------------------- SSO
    def _slug_from_host(request):
        host = (request.headers.get("host") or "").split(":")[0].lower()
        dom = str(cfg.instances_domain).lower()
        if dom and host.endswith("." + dom):
            slug = host[: -(len(dom) + 1)]
            ok, _why = sec.valid_slug(slug)
            if ok:
                return slug
        return None

    @app.get("/sso")
    async def sso_landing(request: Request):
        """The JWT landing (served on <slug>.<domain>/sso through the
        proxy). Signature, exp, slug binding and ONE-TIME jti are all
        checked here; the JWT is self-contained so nothing else is."""
        ip = _ip(request)
        token = request.query_params.get("token") or ""
        slug = _slug_from_host(request) or \
            str(request.query_params.get("slug") or "").lower()
        payload = sec.jwt_decode(token, cfg.sso_key)
        if not payload:
            _audit("sso_rejected", ip=ip, reason="bad signature/shape")
            return HTMLResponse(ui.message_page(
                "SSO failed", "bad or forged token"), status_code=401)
        if int(payload.get("exp", 0)) < time.time():
            _audit("sso_rejected", ip=ip, actor=str(payload.get("sub")),
                   reason="expired")
            return HTMLResponse(ui.message_page(
                "SSO failed", "token expired — use Open again"),
                status_code=401)
        pslug = str(payload.get("slug") or "")
        if slug and pslug != slug:
            _audit("sso_rejected", ip=ip, actor=str(payload.get("sub")),
                   reason="slug mismatch", token_slug=pslug, host_slug=slug)
            return HTMLResponse(ui.message_page(
                "SSO failed", "token is for another instance"),
                status_code=403)
        if not db.jti_consume(str(payload.get("jti")), pslug,
                              str(payload.get("sub")),
                              int(payload.get("exp", 0))):
            _audit("sso_rejected", ip=ip, actor=str(payload.get("sub")),
                   reason="jti replay")
            return HTMLResponse(ui.message_page(
                "SSO failed", "token already used (one-time)"),
                status_code=403)
        ingest_url = str(db.setting("sso_ingest_url:%s" % pslug, "") or "")
        _audit("sso_accepted", actor=str(payload.get("sub")), ip=ip,
               target=pslug, null1=str(payload.get("null1")))
        panel_url = ""
        if _access_mode() == "port":
            irow = db.q("SELECT * FROM instances WHERE slug=?", (pslug,), "one")
            if irow:
                panel_url = _panel_deep_url(irow)
        return HTMLResponse(ui.sso_landing_page(
            str(payload.get("sub")), pslug, ingest_url, token,
            panel_url=panel_url))

    @app.get("/sso/check")
    async def sso_check(request: Request):
        """Variant B (proxy forward_auth): 204 when the Nest session is
        valid AND owns this subdomain; 401 otherwise."""
        sess = _me(request)
        slug = _slug_from_host(request)
        if not sess or not slug:
            return PlainTextResponse("", status_code=401)
        row = db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row or not _owns(sess, row):
            _audit("sso_check_denied", actor=sess["login"]["login"],
                   ip=_ip(request), target=slug)
            return PlainTextResponse("", status_code=401)
        return PlainTextResponse("", status_code=204)

    # ------------------------------------------------------------- admin
    @app.put("/settings/limits")
    async def settings_limits(request: Request):
        sess, err = _require(request, admin=True)
        if err:
            return err
        body = await _json(request)
        changed = {}
        for key, default, lo, hi in (
                ("memory_max_mb", cfg.defaults_memory_max_mb, 50, 4096),
                ("cpu_quota_percent", cfg.defaults_cpu_quota_percent, 5, 400),
                ("disk_soft_gb", cfg.defaults_disk_soft_gb, 1, 1024),
                ("max_instances", cfg.max_instances, 1, 64)):
            if key in body:
                try:
                    v = int(body[key])
                except (TypeError, ValueError):
                    return JSONResponse({"ok": False, "error": "%s must be"
                                         " int" % key}, status_code=400)
                if not lo <= v <= hi:
                    return JSONResponse(
                        {"ok": False, "error": "%s out of range %d..%d"
                         % (key, lo, hi)}, status_code=400)
                db.set_setting(key, v)
                changed[key] = v
        if not changed:
            return JSONResponse({"ok": False, "error": "nothing to change"},
                                status_code=400)
        _audit("limits_changed", actor=sess["login"]["login"],
               ip=_ip(request), **changed)
        # the limits live ON the units (spec 3.5) — existing instances get
        # their unit files rewritten + daemon-reload immediately
        mgr.reapply_limits()
        return {"ok": True, "changed": changed}

    @app.get("/settings/limits")
    async def settings_limits_get(request: Request):
        sess, err = _require(request, admin=True)
        if err:
            return err
        return {"ok": True,
                "memory_max_mb": db.setting("memory_max_mb",
                                            cfg.defaults_memory_max_mb),
                "cpu_quota_percent": db.setting("cpu_quota_percent",
                                                cfg.defaults_cpu_quota_percent),
                "disk_soft_gb": db.setting("disk_soft_gb",
                                           cfg.defaults_disk_soft_gb),
                "max_instances": db.setting("max_instances",
                                            cfg.max_instances)}

    @app.put("/settings/instance")
    async def settings_instance(request: Request):
        """Per-instance integration settings (v1: the sso-gate ingest URL —
        the FULL /ingest/sso-gate?key=... URL copied from the instance's
        Plugins page; Nest never learns the key separately)."""
        sess, err = _require(request, admin=True)
        if err:
            return err
        body = await _json(request)
        slug = str(body.get("slug") or "").strip().lower()
        row = db.q("SELECT 1 FROM instances WHERE slug=?", (slug,), "one")
        if not row:
            return JSONResponse({"ok": False, "error": "unknown slug"},
                                status_code=404)
        url = str(body.get("sso_ingest_url") or "").strip()
        if url and not url.startswith("http"):
            return JSONResponse({"ok": False, "error": "must be http(s)"},
                                status_code=400)
        db.set_setting("sso_ingest_url:%s" % slug, url)
        _audit("settings_changed", actor=sess["login"]["login"],
               ip=_ip(request), target=slug, sso_ingest_url=bool(url))
        return {"ok": True}

    @app.post("/admin/reset-password")
    async def admin_reset_password(request: Request):
        sess, err = _require(request, admin=True)
        if err:
            return err
        body = await _json(request)
        login = str(body.get("login") or "").strip().lower()
        mode = str(body.get("mode") or "temp").lower()
        row = db.q("SELECT * FROM logins WHERE login=? AND active=1",
                   (login,), "one")
        if not row:
            return JSONResponse({"ok": False, "error": "unknown login"},
                                status_code=404)
        if mode == "magic":
            token = sec.new_token()
            ttl = int(cfg.magic_ttl_min)
            db.exec("INSERT INTO magic_links (token, login_id, purpose,"
                    " ttl_minutes, created_at) VALUES (?,?, 'login', ?, ?)",
                    (token, row["id"], ttl, _now()))
            _audit("password_reset", actor=sess["login"]["login"],
                   ip=_ip(request), target=login, mode="magic", ttl_min=ttl)
            return {"ok": True, "mode": "magic", "ttl_min": ttl,
                    "link": "/auth/magic/verify?token=%s"
                            % urllib.parse.quote(token)}
        temp = sec.new_temp_password()
        db.exec("UPDATE logins SET password_hash=?, must_change=1 WHERE id=?",
                (sec.hash_password(temp), row["id"]))
        _audit("password_reset", actor=sess["login"]["login"],
               ip=_ip(request), target=login, mode="temp")
        return {"ok": True, "mode": "temp", "password": temp,
                "note": "shown ONCE — the user must change it on first login"}

    @app.get("/audit")
    async def audit_view(request: Request):
        sess, err = _require(request, admin=True)
        if err:
            return err
        limit = min(int(request.query_params.get("limit") or 100), 500)
        action = request.query_params.get("action") or None
        rows = db.audit_tail(limit=limit, action=action)
        return {"ok": True, "items": [dict(r) for r in rows]}

    @app.post("/admin/backup")
    async def admin_backup(request: Request):
        sess, err = _require(request, admin=True)
        if err:
            return err
        made = backupmod.backup_now(cfg, db, log,
                                    issuer_db_path=os.environ.get(
                                        "NEST_ISSUER_DB", ""))
        _audit("backup_run", actor=sess["login"]["login"], ip=_ip(request),
               archives=len(made))
        return {"ok": True, "archives": len(made)}

    @app.get("/stats")
    async def stats(request: Request):
        sess, err = _require(request)
        if err:
            return err
        used = db.q("SELECT COUNT(*) n FROM instances", mode="one")["n"]
        return {"ok": True, "instances": used, "max": int(cfg.max_instances),
                "logins": db.q("SELECT COUNT(*) n FROM logins WHERE active=1",
                               mode="one")["n"]}

    # ------------------------------------------------------------------ me
    @app.get("/me")
    async def me(request: Request):
        sess = _me(request)
        if not sess:
            return JSONResponse({"ok": False, "error": "no session"},
                                status_code=401)
        row = sess["login"]
        return {"ok": True, "login": row["login"], "null1": row["null1"],
                "is_admin": bool(row["is_admin"]),
                "must_change": bool(row["must_change"]),
                "csrf": sess["csrf"]}

    # ------------------------------------------------------------------ ui
    @app.get("/panel")
    async def panel(request: Request):
        sess = _me(request)
        if not sess:
            return RedirectResponse("/", status_code=302)
        return HTMLResponse(ui.panel_page())

    return app
