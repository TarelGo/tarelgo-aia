"""TarelGo AIA — auth routes: login, first-run setup, logout."""
import secrets

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import config, db, security
from .app import PANEL, audit, form_of, render

router = APIRouter()


@router.get("/login")
def login_page(request: Request):
    if security.admin_hash_set() and security.read_session(request.cookies.get(security.SESSION_COOKIE, "")):
        return RedirectResponse(PANEL + "/dashboard", status_code=302)
    ip = request.client.host if request.client else "-"
    blocked = security.login_blocked_until(ip)
    csrf = request.cookies.get(security.CSRF_COOKIE, "") or security.new_csrf_pre()
    resp = render(request, "login.html", {"error": "", "blocked_until": blocked, "csrf": csrf,
                                          "remember_days": config.SESSION_REMEMBER_DAYS})
    resp.set_cookie(security.CSRF_COOKIE, csrf, max_age=3600, httponly=True,
                    samesite="strict", secure=config.HTTPS_ONLY, path=PANEL)
    return resp


@router.post("/login")
async def login_submit(request: Request):
    form = await form_of(request)
    ip = request.client.host if request.client else "-"
    passphrase = form.get("passphrase", "")
    code = form.get("code", "")

    blocked = security.login_blocked_until(ip)
    from datetime import datetime
    if blocked and datetime.now() < blocked:
        return render(request, "login.html", {
            "error": f"Too many failed attempts. Try after {blocked.strftime('%H:%M')}.",
            "blocked_until": blocked,
            "csrf": request.cookies.get(security.CSRF_COOKIE, ""),
            "remember_days": config.SESSION_REMEMBER_DAYS,
        })

    ok = security.verify_passphrase(db.kv_get("admin_hash"), passphrase)
    if ok and security.totp_enabled():
        ok = security.totp_ok(security.totp_secret(), code)

    if not ok:
        security.login_register_fail(ip)
        security.audit(ip, "login.fail")
        return render(request, "login.html", {
            "error": "Wrong passphrase or TOTP code.",
            "blocked_until": security.login_blocked_until(ip),
            "csrf": request.cookies.get(security.CSRF_COOKIE, ""),
            "remember_days": config.SESSION_REMEMBER_DAYS,
        })

    security.login_register_ok(ip)
    security.audit(ip, "login.ok")
    # v0.3.5: "Keep me signed in" -> the session (and the cookie) live for
    # SESSION_REMEMBER_DAYS days instead of the short sliding TTL.
    remember = bool(config.SESSION_REMEMBER_DAYS) and form.get("remember") in ("1", "on", "true")
    ttl = (config.SESSION_REMEMBER_DAYS * 86400) if remember else config.SESSION_TTL_MIN * 60
    if remember:
        security.audit(ip, "login.remember", f"session extended to {config.SESSION_REMEMBER_DAYS} days")
    resp = RedirectResponse(PANEL + "/dashboard", status_code=302)
    resp.set_cookie(security.SESSION_COOKIE, security.new_session(remember=remember),
                    max_age=ttl, httponly=True,
                    samesite="strict", secure=config.HTTPS_ONLY, path=PANEL)
    resp.delete_cookie(security.CSRF_COOKIE, path=PANEL)
    return resp


@router.get("/setup")
def setup_page(request: Request):
    if security.admin_hash_set():
        return RedirectResponse(PANEL + "/login", status_code=302)
    csrf = request.cookies.get(security.CSRF_COOKIE, "") or security.new_csrf_pre()
    secret = security.totp_secret()
    resp = render(request, "setup.html", {
        "error": "", "totp_secret": secret, "totp_uri": security.totp_uri(secret),
        "qr": security.totp_qr_datauri(secret), "csrf": csrf,
    })
    resp.set_cookie(security.CSRF_COOKIE, csrf, max_age=3600, httponly=True,
                    samesite="strict", secure=config.HTTPS_ONLY, path=PANEL)
    return resp


@router.post("/setup")
async def setup_submit(request: Request):
    if security.admin_hash_set():
        return RedirectResponse(PANEL + "/login", status_code=302)
    form = await form_of(request)
    if not form.get("_csrf") or form["_csrf"] != request.cookies.get(security.CSRF_COOKIE, ""):
        from fastapi.responses import PlainTextResponse
        return PlainTextResponse("CSRF token mismatch — reload the page", status_code=403)
    p1 = form.get("passphrase", "")
    p2 = form.get("passphrase2", "")
    code = form.get("code", "")
    secret = security.totp_secret()
    if len(p1) < 16:
        return render(request, "setup.html", {
            "error": "Passphrase must be at least 16 characters.",
            "totp_secret": secret, "totp_uri": security.totp_uri(secret),
            "qr": security.totp_qr_datauri(secret),
            "csrf": request.cookies.get(security.CSRF_COOKIE, ""),
        })
    if p1 != p2:
        return render(request, "setup.html", {
            "error": "Passphrases do not match.",
            "totp_secret": secret, "totp_uri": security.totp_uri(secret),
            "qr": security.totp_qr_datauri(secret),
            "csrf": request.cookies.get(security.CSRF_COOKIE, ""),
        })
    if not security.totp_ok(secret, code):
        return render(request, "setup.html", {
            "error": "TOTP code does not match — check the authenticator app.",
            "totp_secret": secret, "totp_uri": security.totp_uri(secret),
            "qr": security.totp_qr_datauri(secret),
            "csrf": request.cookies.get(security.CSRF_COOKIE, ""),
        })
    security.set_admin(p1)
    security.totp_confirm(secret)
    ip = request.client.host if request.client else "-"
    security.audit(ip, "setup.complete")
    db.event("info", "security", "Admin created: argon2id passphrase + TOTP 2FA enabled.")
    resp = RedirectResponse(PANEL + "/dashboard", status_code=302)
    resp.set_cookie(security.SESSION_COOKIE, security.new_session(),
                    max_age=config.SESSION_TTL_MIN * 60, httponly=True,
                    samesite="strict", secure=config.HTTPS_ONLY, path=PANEL)
    return resp


@router.post("/logout")
async def logout(request: Request):
    audit(request, "logout")
    resp = RedirectResponse(PANEL + "/login", status_code=302)
    resp.delete_cookie(security.SESSION_COOKIE, path=PANEL)
    return resp
