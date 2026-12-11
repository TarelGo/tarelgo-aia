"""TarelGo AIA — FastAPI application: security middleware, mounts, rendering.

Public surface:
  /health              — liveness probe (no auth)
  /favicon.ico         — the TarelGo mark (no auth, v0.3.4: no more 404s)
  /<ADMIN_PATH>/...    — the hidden admin panel (everything else is 404)
"""
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from urllib.parse import urlencode

from .. import config, db, security
from ..engine import scheduler

import pathlib
import time
from datetime import datetime, timezone

WEB_DIR = pathlib.Path(__file__).resolve().parent

app = FastAPI(title="TarelGo AIA", version=config.VERSION,
              docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

PANEL = "/" + config.ADMIN_PATH
PUBLIC_PATHS = {"/health", "/static", "/favicon.ico"}


# ------------------------------------------------------------------ helpers
def unread_events() -> int:
    row = db.one("SELECT COUNT(*) c FROM events WHERE read=0")
    return row["c"] if row else 0


def _filter_domains_str(value: str) -> str:
    """JSON domain list -> comma string for form inputs."""
    import json as _json
    try:
        return ", ".join(_json.loads(value or "[]"))
    except ValueError:
        return ""


def _filter_pretty_json(value: str) -> str:
    import json as _json
    try:
        return _json.dumps(_json.loads(value or "{}"), indent=2, ensure_ascii=False)
    except ValueError:
        return value


templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))
templates.env.filters["domains_str"] = _filter_domains_str
templates.env.filters["pretty_json"] = _filter_pretty_json


# ------------------------------------------------- sortable tables (v0.4.0)
def sort_args(request: Request, allowed: dict, default: str,
              default_dir: str = "desc") -> tuple[str, str]:
    """Parse ?sort=&dir= against a whitelist of column keys.
    Returns (sort, dir). Every list route decides its own ORDER BY from it;
    the default everywhere is the newest rows first."""
    sort = request.query_params.get("sort", default)
    d = (request.query_params.get("dir") or default_dir).lower()
    if sort not in allowed:
        sort = default
    if d not in ("asc", "desc"):
        d = default_dir
    return sort, d


def order_sql(col_map: dict, sort: str, d: str, fallback: str) -> str:
    """Whitelist -> SQL ORDER BY fragment. col_map values may carry {dir}
    placeholders (direction applied per column: "created_at {dir}, id {dir}")
    or be plain expressions that get the direction appended."""
    expr = col_map.get(sort, fallback)
    direction = "ASC" if d == "asc" else "DESC"
    return expr.replace("{dir}", direction) if "{dir}" in expr else expr + " " + direction


def sort_url(request: Request, col: str) -> str:
    """URL for a clickable column header: flips direction when the column is
    already sorted, otherwise starts newest-first. Preserves other filters."""
    params = dict(request.query_params)
    cur, d = params.get("sort"), (params.get("dir") or "").lower()
    if cur == col and d == "desc":
        d = "asc"
    else:
        d = "desc"
    params["sort"] = col
    params["dir"] = d
    return f"{request.url.path}?{urlencode(params)}"


templates.env.globals["sort_url"] = sort_url


def render(request: Request, name: str, ctx: dict):
    sess = getattr(request.state, "sess", None)
    # v0.4.0: the server clock for the sidebar — the very clock every log,
    # journal and run timestamp is written with (UTC).
    _now = datetime.now(timezone.utc)
    base = {
        "request": request,
        "version": config.VERSION,
        "ecosystem_url": config.ECOSYSTEM_URL,
        "ecosystem_name": config.ECOSYSTEM_NAME,
        "panel": PANEL,
        "csrf": security.csrf_for_session(sess) if sess else (request.state.csrf_pre if hasattr(request.state, "csrf_pre") else ""),
        "bell": unread_events(),
        "breeds": config.BREEDS,
        "families": config.NEURO_FAMILIES,
        "families_stamp": config.NEURO_FAMILIES_STAMP,
        "flash": request.query_params.get("msg", ""),
        "flash_err": request.query_params.get("err", ""),
        "kill": db.kv_get("kill_switch") == "1",
        # v0.3.4: UI preferences + engine limits for the help texts
        "tooltips": db.kv_get("ui_tooltips", "1") == "1",
        "tree_max_depth": config.TREE_MAX_DEPTH,
        "tree_max_actions": config.TREE_MAX_ACTIONS,
        "server_epoch": int(_now.timestamp()),
        "server_now": _now.strftime("%Y-%m-%d %H:%M:%S"),
    }
    base.update(ctx)
    return templates.TemplateResponse(request, name, base)


async def form_of(request: Request) -> dict:
    # Guard (below) parses every authenticated panel POST body once for the
    # CSRF check and caches it on request.state.form (State is backed by the
    # ASGI scope, so the endpoint sees the same object). On starlette >= 1.0
    # form() consumes the body via stream() and the middleware replays an
    # empty body downstream — re-reading request.form() here would return {}.
    # Pre-auth POSTs (setup/login) bypass the CSRF block, so state.form is
    # unset there and we parse the fresh body as before.
    f = getattr(request.state, "form", None)
    if f is None:
        f = await request.form()
    return dict(f)


def check_csrf(request: Request, form: dict) -> bool:
    """POSTs inside the panel must carry the session-bound CSRF token.
    Pre-auth routes (login/setup) use double-submit cookie instead."""
    token = form.get("_csrf", "")
    sess = getattr(request.state, "sess", None)
    if sess:
        return bool(token) and token == security.csrf_for_session(sess)
    pre = request.cookies.get(security.CSRF_COOKIE, "")
    return bool(token) and pre and token == pre


def audit(request: Request, action: str, details: str = "") -> None:
    ip = request.client.host if request.client else "-"
    security.audit(ip, action, details)


# ------------------------------------------------------------------ middleware
class Guard(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        if any(path == p or path.startswith(p + "/") for p in PUBLIC_PATHS):
            return await call_next(request)

        if not path.startswith(PANEL):
            return PlainTextResponse("Not found", status_code=404)

        ip = request.client.host if request.client else "-"
        if config.IP_ALLOWLIST and ip not in config.IP_ALLOWLIST:
            return PlainTextResponse("Forbidden", status_code=403)

        inner = path[len(PANEL):] or "/"
        sess_token = request.cookies.get(security.SESSION_COOKIE, "")
        sess = security.read_session(sess_token)
        request.state.sess = sess
        request.state.csrf_pre = request.cookies.get(security.CSRF_COOKIE, "")

        # First-run setup wizard is reachable without a session
        if not security.admin_hash_set():
            if inner.startswith("/setup") or inner in ("/", "/login"):
                response = await call_next(request)
                if inner in ("/", "/login"):
                    return RedirectResponse(PANEL + "/setup", status_code=302)
                return response
            return RedirectResponse(PANEL + "/setup", status_code=302)

        if inner in ("/", ""):
            if sess:
                return RedirectResponse(PANEL + "/dashboard", status_code=302)
            response = RedirectResponse(PANEL + "/login", status_code=302)
            return response

        if inner.startswith("/login") or inner.startswith("/logout"):
            return await call_next(request)

        if not sess:
            return RedirectResponse(PANEL + "/login", status_code=302)

        # CSRF for POSTs inside the panel
        if request.method == "POST":
            f = await request.form()
            request.state.form = f  # raw FormData: handlers may need getlist()
            if not check_csrf(request, dict(f)):
                return PlainTextResponse("CSRF token mismatch — reload the page", status_code=403)

        response = await call_next(request)

        # Sliding TTL: refresh when more than half of the session's own TTL
        # elapsed. v0.3.5: remembered sessions slide across days, plain ones
        # across minutes.
        import time as _t
        ttl = security.session_ttl_sec(sess) if sess else 0
        if sess and sess.get("exp", 0) - _t.time() < ttl / 2:
            response.set_cookie(
                security.SESSION_COOKIE, security.refresh_session(sess),
                max_age=ttl, httponly=True,
                samesite="strict", secure=config.HTTPS_ONLY, path=PANEL,
            )
        return response


app.add_middleware(Guard)


@app.middleware("http")
async def secure_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline' "
        "https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; "
        "script-src 'self' 'unsafe-inline' https://unpkg.com; connect-src 'self'"
    )
    return response


@app.get("/health")
def health():
    # v0.4.2: "pride" replaces "herd" (the herd grew up); the old key stays
    # for any script that already parses /health.
    return {"status": "ok", "app": "tarelgo-aia", "version": config.VERSION,
            "pride": {"aia": "AIA", "aiki": "AIKI", "neuro": "NEURO"},
            "herd": {"aia": "AIA", "aiki": "AIKI", "neuro": "NEURO"}}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    # v0.3.4: a real mark instead of a 404 in every access log.
    return FileResponse(WEB_DIR / "static" / "favicon.ico", media_type="image/x-icon")


# ------------------------------------------------------------------ lifecycle
@app.on_event("startup")
def _startup():
    db.init()
    if config.SCHEDULER_ON:
        scheduler.start()
    if config._WARN_NO_ADMIN_PATH:
        db.event("warn", "security",
                 "AIA_ADMIN_PATH is empty — a random panel path was generated for this run. "
                 "Set it in .env for a stable hidden URL.")
    # Plugins (v0.3.0): discover manifests, load everything enabled.
    # Wrapped: a broken plugin subsystem must never block boot.
    try:
        from ..plugins import manager
        manager.startup()
    except Exception as _exc:  # noqa: BLE001
        db.event("error", "plugin", f"plugin subsystem failed to start: {_exc}")


@app.on_event("shutdown")
def _shutdown():
    scheduler.stop()
    try:
        from ..plugins import manager
        manager.shutdown()
    except Exception:
        pass


# ------------------------------------------------------------------ routers
from . import routes_auth, routes_agents, routes_endpoints, routes_tasks, routes_ops, routes_chat, routes_plugins  # noqa: E402

prefix = PANEL
app.include_router(routes_auth.router, prefix=prefix)
app.include_router(routes_agents.router, prefix=prefix)
app.include_router(routes_endpoints.router, prefix=prefix)
app.include_router(routes_tasks.router, prefix=prefix)
app.include_router(routes_ops.router, prefix=prefix)
app.include_router(routes_chat.router, prefix=prefix)
app.include_router(routes_plugins.router, prefix=prefix)
