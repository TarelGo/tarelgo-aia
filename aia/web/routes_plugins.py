"""TarelGo AIA — Plugins page: discovery, enable/disable, plugin secrets.

Everything here is admin-only (the whole panel is) and CSRF-protected.
Every mutation lands in the audit log. Secrets are stored Fernet-encrypted
under a plugin-only namespace and shown masked; a plugin decrypts its own
secret only at the moment it calls ctx.secret().

v0.3.4: Telegram setup wizard — paste the BotFather token, press Start in
the bot, the wizard captures chat_id / allowed_users via getUpdates and
writes them into the plugin config. No curl, no terminal. The wizard talks
to config.TG_API_BASE (AIA_TG_API_BASE), so it also works against a
self-hosted Bot API server; the transport plugin itself keeps using
api.telegram.org.

Deck wave (dashboard): the default /plugins view is now the Plugin Deck
(templates/plugins_deck.html) — system shelf on top, categories, inline
settings, search/filters/sort, mass ops. Category/system metadata comes
from the web-layer catalog (aia/web/plugin_catalog.py): the manifest
schema gate is a closed set, so those flags deliberately live here, not
in plugin.yaml. ?view=classic keeps the old table alive. The deck also
gains POST /plugins/{name}/test — a READ-ONLY health probe (manifest
parse + config/secret coverage + recent event-bell lines); no plugin
code is executed, the result is cached in kv for the card's 'last check'.
"""
import json
import secrets as pysecrets
import time
from datetime import datetime, timezone

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import config, crypto, db
from ..plugins import manager
from . import plugin_catalog
from .app import PANEL, audit, form_of, order_sql, render, sort_args

router = APIRouter()

BADGE = {"loaded": "green", "degraded": "amber", "error": "red",
         "discovered": "grey"}
TG_SETUP = "telegram-approval"   # the only plugin the wizard configures


def _plugin_rows(request: Request, sort: str = "created", d: str = "desc") -> list[dict]:
    # v0.4.0: sortable plugin table; default = newest discovery first.
    cols = {
        "name": "name COLLATE NOCASE",
        "version": "version {dir}, name COLLATE NOCASE {dir}",
        "status": "status {dir}, name COLLATE NOCASE {dir}",
        "created": "discovered_at {dir}, name COLLATE NOCASE {dir}",
    }
    direction = "ASC" if d == "asc" else "DESC"
    order = cols.get(sort, f"discovered_at {direction}, name COLLATE NOCASE {direction}")
    order = order.replace("{dir}", direction)
    rows = db.q(f"SELECT * FROM plugins ORDER BY {order}")
    out = []
    for r in rows:
        perms = {}
        actions = []
        try:
            perms = json.loads(r["permissions"] or "{}")
        except ValueError:
            pass
        try:
            actions = json.loads(r["actions"] or "[]")
        except ValueError:
            pass
        secrets = [{
            "key": k,
            "mask": manager.secret_mask(r["name"], k) if db.kv_get(
                f"plugin_secret:{r['name']}:{k}") else "",
        } for k in (perms.get("secrets") or [])]
        config_keys = [{
            **c,
            "value": db.kv_get(f"plugin_config:{r['name']}:{c['key']}", c.get("default", "")),
        } for c in (perms.get("config") or [])]
        out.append({
            "row": r,
            "perms": perms,
            "actions": actions,
            "secrets": secrets,
            "config": config_keys,
            "badge": BADGE.get(r["status"], "grey"),
            "loaded": manager.is_loaded(r["name"]),
            "ingest_url": _ingest_url(request, r, perms),
            # v0.6.0 (API 2.0): security surface, parsed live from the
            # manifest — the DB row keeps only permissions/actions JSON.
            "security": _security_view(r["name"]),
            # Deck wave: shelf metadata + card state, all derived, none of
            # it stored — the DB and the manifests stay exactly as they are.
            "cat": plugin_catalog.catalog_for(r["name"]),
            "ui_status": _ui_status(r),
            "is_new": _is_new(r["discovered_at"]),
            "last_test": _last_test(r["name"]),
            "search_blob": " ".join(
                [r["name"], r["summary"] or "",
                 plugin_catalog.catalog_for(r["name"])["title"]]
                + [str(a.get("name", "")) for a in actions]
            ).lower(),
        })
    return out


def _ui_status(row) -> str:
    """Deck status vocabulary: on / off / degraded / quarantined.
    An enabled plugin that has not been loaded yet (fresh discovery) is
    simply 'on' — the kernel loads it on the next enable/rescan cycle."""
    if not row["enabled"]:
        return "off"
    return {"loaded": "on", "degraded": "degraded",
            "error": "quarantined"}.get(row["status"], "on")


def _is_new(discovered_at: str) -> bool:
    """NEW badge: discovered within the last 7 days. discovered_at is the
    SQLite datetime('now') string (UTC); a malformed stamp is just not new."""
    try:
        dt = datetime.strptime((discovered_at or "")[:19], "%Y-%m-%d %H:%M:%S")
        return (datetime.now(timezone.utc).replace(tzinfo=None) - dt).days < 7
    except ValueError:
        return False


def _last_test(name: str) -> dict | None:
    raw = db.kv_get(f"plugin_test:{name}")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _deck_stats(rows: list[dict]) -> dict:
    """Shelf summary for the deck: per-category counts + the onboarding
    banner state (nothing beyond the system shelf is enabled yet)."""
    groups = []
    for key in plugin_catalog.CATEGORY_ORDER:
        label = plugin_catalog.CATEGORY_LABELS[key]
        plugs = [p for p in rows if p["cat"]["key"] == key]
        groups.append({
            "key": key,
            "title": label["title"],
            "blurb": label["blurb"],
            "locked": bool(label.get("locked")),
            "plugins": plugs,
            "enabled": sum(1 for p in plugs if p["row"]["enabled"]),
            "trouble": sum(1 for p in plugs if p["ui_status"] in ("degraded", "quarantined")),
        })
    enabled = sum(1 for p in rows if p["row"]["enabled"])
    system_enabled = sum(1 for p in rows if p["cat"]["is_system"] and p["row"]["enabled"])
    return {
        "groups": groups,
        "total": len(rows),
        "enabled": enabled,
        "system_total": sum(1 for p in rows if p["cat"]["is_system"]),
        "system_enabled": system_enabled,
        "trouble": sum(1 for p in rows if p["ui_status"] in ("degraded", "quarantined")),
        "new": sum(1 for p in rows if p["is_new"]),
        "onboarded": bool(rows) and enabled > 0 and enabled == system_enabled,
    }


def _security_view(name: str) -> dict:
    """API 2.0 fields for the Plugins page: hooks, priority, failure policy,
    default-on flag, declared event subscriptions. Missing manifest = empty."""
    try:
        from ..plugins import spec as spec_mod
        p = spec_mod.parse(config.PLUGINS_DIR / name / "plugin.yaml")
        return {"hooks": p["hooks"], "priority": p["priority"],
                "on_failure": p["on_failure"], "default_on": p["default_on"],
                "events": p["events"], "provides_ui_config": p["provides_ui_config"],
                "sandbox": p.get("sandbox", False)}
    except Exception:  # noqa: BLE001 — the page must render even for broken manifests
        return {}


def _ingest_url(request: Request, row, perms: dict) -> str:
    """Full copy-paste webhook URL for plugins that declare ingest (API 1.4).
    Empty for everyone else. The key is generated on first display and stays
    stable until the admin deletes it with the Cleanup tools."""
    if not perms.get("ingest") or row["status"] == "error":
        return ""
    try:
        base = config.INGEST_PUBLIC_BASE or str(request.base_url).rstrip("/")
        return f"{base}/ingest/{row['name']}?key={manager.ingest_key(row['name'])}"
    except (ValueError, RuntimeError):
        return ""


@router.get("/plugins")
def plugins_page(request: Request):
    sort, d = sort_args(request, {"name", "version", "status", "created"}, "created")
    ctx = {
        "rows": _plugin_rows(request, sort, d),
        "plugins_on": config.PLUGINS_ON,
        "plugins_dir": str(config.PLUGINS_DIR),
        "api_version": config.PLUGIN_API_VERSION,
        "hook_timeout": config.PLUGIN_HOOK_TIMEOUT_S,
        "action_timeout": config.PLUGIN_ACTION_TIMEOUT_S,
        "sort": sort, "dir": d,
    }
    if request.query_params.get("view") == "classic":
        return render(request, "plugins.html", ctx)      # the old wall, kept on purpose
    ctx["deck"] = _deck_stats(ctx["rows"])
    return render(request, "plugins_deck.html", ctx)


@router.post("/plugins/rescan")
async def plugins_rescan(request: Request):
    results = manager.discover()
    bad = [r for r in results if not r["ok"]]
    audit(request, "plugins.rescan",
          f"{len(results)} manifest(s), {len(bad)} problem(s)")
    if bad:
        msg = "Rescan found problems: " + "; ".join(
            f"{r['name']}: {r['error']}" for r in bad[:3])
        return RedirectResponse(PANEL + "/plugins?err=" + msg.replace(" ", "+"),
                                status_code=302)
    n = len(results)
    return RedirectResponse(PANEL + f"/plugins?msg=Rescan+done:+{n}+manifest(s)+found",
                            status_code=302)


@router.post("/plugins/{name}/enable")
async def plugin_enable(request: Request, name: str):
    if not config.PLUGINS_ON:
        return RedirectResponse(PANEL + "/plugins?err=Plugin+system+is+off+(AIA_PLUGINS=0)",
                                status_code=302)
    ok, msg = manager.enable(name)
    audit(request, "plugin.enable", f"{name}: {msg}")
    db.event("info" if ok else "error", "plugin",
             f"plugin '{name}' enable {'OK' if ok else 'FAILED'}: {msg}")
    dest = "msg" if ok else "err"
    return RedirectResponse(PANEL + f"/plugins?{dest}=Enable+{name}:+{msg.replace(' ', '+')}",
                            status_code=302)


@router.post("/plugins/{name}/disable")
async def plugin_disable(request: Request, name: str):
    ok, msg = manager.disable(name)
    audit(request, "plugin.disable", f"{name}: {msg}")
    return RedirectResponse(PANEL + f"/plugins?msg=Plugin+{name}+disabled",
                            status_code=302)


@router.post("/plugins/{name}/secret")
async def plugin_secret_set(request: Request, name: str):
    form = await form_of(request)
    key = (form.get("key") or "").strip()
    value = (form.get("value") or "").strip()
    try:
        manager.set_secret(name, key, value)
    except ValueError as exc:
        return RedirectResponse(PANEL + f"/plugins?err={str(exc).replace(' ', '+')}",
                                status_code=302)
    audit(request, "plugin.secret.set", f"{name}:{key}")
    return RedirectResponse(PANEL + f"/plugins?msg=Secret+{key}+saved+for+{name}",
                            status_code=302)


@router.post("/plugins/{name}/config")
async def plugin_config_set(request: Request, name: str):
    form = await form_of(request)
    values = {k: (v or "").strip() for k, v in form.items() if k != "_csrf"}
    try:
        saved = manager.set_config_values(name, values)
    except ValueError as exc:
        return RedirectResponse(PANEL + f"/plugins?err={str(exc).replace(' ', '+')}",
                                status_code=302)
    audit(request, "plugin.config.set", f"{name}: {', '.join(sorted(saved))}")
    db.event("info", "plugin", f"config updated for '{name}': {', '.join(sorted(saved))}")
    return RedirectResponse(PANEL + f"/plugins?msg=Config+saved+for+{name}",
                            status_code=302)


# ------------------------------------------------------------- deck: Test
# Read-only health probe behind the deck's Test button. It NEVER executes
# plugin code: it parses the manifest, reports config/secret coverage
# against what the admin actually filled in, and quotes the last few event
# bell lines mentioning the plugin. The answer is cached in kv so the card
# shows a persistent 'last check' badge on the next page load.


def _plugin_health(name: str) -> dict:
    row = db.one("SELECT * FROM plugins WHERE name=?", [name])
    if not row:
        return {"ok": False, "verdict": "error", "at": _utcnow(),
                "lines": [f"'{name}' is not discovered — rescan the plugins folder"]}
    name = row["name"]                     # the DB row is the source of truth
    lines: list[str] = []
    verdict = "ok"
    try:
        from ..plugins import spec as spec_mod
        p = spec_mod.parse(config.PLUGINS_DIR / name / "plugin.yaml")
        lines.append(f"manifest OK — v{p['version']}, api {p['api']}, "
                     f"{len(p['actions'])} action(s), priority {p['priority']}, {p['on_failure']}")
        if p.get("sandbox"):
            lines.append("runs sandboxed (own subprocess, fail-closed)")
    except Exception as exc:  # noqa: BLE001 — the probe must answer, never raise
        verdict = "error"
        lines.append(f"manifest FAILED: {str(exc)[:160]}")
    try:
        perms = json.loads(row["permissions"] or "{}")
    except ValueError:
        perms = {}
    cfg = perms.get("config") or []
    missing_cfg = [c["key"] for c in cfg
                   if not str(db.kv_get(f"plugin_config:{name}:{c['key']}",
                                        c.get("default", "")) or "").strip()
                   and not str(c.get("default", "") or "").strip()]
    if missing_cfg:
        verdict = "warn" if verdict == "ok" else verdict
        lines.append("config not set (defaults apply): " + ", ".join(missing_cfg[:6]))
    else:
        lines.append(f"config covered ({len(cfg)} key(s))")
    declared_sec = perms.get("secrets") or []
    missing_sec = [s for s in declared_sec
                   if not db.kv_get(f"plugin_secret:{name}:{s}")]
    if missing_sec:
        verdict = "warn" if verdict == "ok" else verdict
        lines.append("secrets not set: " + ", ".join(missing_sec[:6]))
    else:
        lines.append(f"secrets covered ({len(declared_sec)} key(s))")
    if row["status"] == "degraded":
        verdict = "warn" if verdict == "ok" else verdict
        lines.append(f"kernel marks it DEGRADED: {str(row['error'] or '')[:140]}")
    elif row["status"] == "error":
        verdict = "error"
        lines.append(f"kernel marks it ERROR: {str(row['error'] or '')[:140]}")
    if not row["enabled"]:
        lines.append("plugin is OFF — enable it to load hooks and actions")
    mentions = db.q("SELECT ts, level, message FROM events WHERE message LIKE ? "
                    "ORDER BY id DESC LIMIT 5", [f"%{name}%"])
    if mentions:
        lines.append("event bell (last mentions):")
        for e in mentions:
            lines.append(f"  {e['ts']} [{e['level']}] {str(e['message'])[:110]}")
    else:
        lines.append("no recent mentions in the event bell")
    return {"ok": verdict != "error", "verdict": verdict,
            "at": _utcnow(), "lines": lines[:14]}


@router.post("/plugins/{name}/test")
async def plugin_test(request: Request, name: str):
    rec = _plugin_health(name)
    row = db.one("SELECT name FROM plugins WHERE name=?", [name])
    if row:
        db.kv_set(f"plugin_test:{row['name']}", json.dumps(rec))
    audit(request, "plugin.test", f"{name}: {rec['verdict']}")
    return JSONResponse(rec)


# --------------------------------------------------- Telegram setup wizard
# v0.3.4: paste token -> press Start in the bot -> chat_id/allowed_users are
# captured automatically. The nonce round-trips through Telegram itself: only
# the admin who can see the generated t.me link can complete the setup.


def _tg_token() -> str:
    token = db.kv_get(f"plugin_secret:{TG_SETUP}:bot_token")
    return crypto.decrypt(token) if token else ""


def _tg_api(method: str, token: str, params: dict | None = None):
    """One Bot API call; raises ValueError with the API description on error.
    Every message is scrubbed: httpx errors embed the full URL, which carries
    the bot token."""
    try:
        r = httpx.get(f"{config.TG_API_BASE}/bot{token}/{method}",
                      params=params or {}, timeout=10.0)
        data = r.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise ValueError(str(f"{type(exc).__name__}: {exc}")[:120].replace(token, "***")) from exc
    if not data.get("ok"):
        raise ValueError(str(data.get("description") or f"HTTP {r.status_code}"))
    return data.get("result")


def _setup_record(nonce: str):
    raw = db.kv_get(f"tg_setup:{nonce}")
    if not raw:
        return None
    try:
        rec = json.loads(raw)
    except ValueError:
        return None
    if time.time() - float(rec.get("created", 0)) > config.TG_SETUP_NONCE_TTL_MIN * 60:
        db.kv_del(f"tg_setup:{nonce}")
        return None
    return rec


def _setup_page(request: Request, state: str = "form", **extra):
    return render(request, "telegram_setup.html", {
        "state": state, "plugin": TG_SETUP, **extra})


@router.get("/plugins/telegram-setup")
def telegram_setup(request: Request):
    nonce = request.query_params.get("state", "")
    if not nonce:
        return _setup_page(request, "form", err=request.query_params.get("err", ""))
    rec = _setup_record(nonce)
    if rec is None:
        return _setup_page(request, "form",
                           err="Setup link expired or already used — start again")
    # One non-holding getUpdates sweep per page load; the page auto-refreshes.
    err = ""
    try:
        updates = _tg_api("getUpdates", _tg_token(), {
            "timeout": 0, "offset": int(rec.get("offset", 0)),
            "allowed_updates": '["message"]'})
        offset = int(rec.get("offset", 0))
        for u in updates or []:
            offset = int(u.get("update_id") or 0) + 1
            msg = u.get("message") or {}
            chat = (msg.get("chat") or {}).get("id")
            uid = (msg.get("from") or {}).get("id") or 0
            text = (msg.get("text") or "").strip()
            if chat is None or text != f"/start setup_{nonce}":
                continue
            users = [x for x in (db.kv_get(
                f"plugin_config:{TG_SETUP}:allowed_users") or "").replace(" ", "").split(",") if x]
            if str(uid) not in users:
                users.append(str(uid))
            manager.set_config_values(TG_SETUP, {
                "chat_id": str(chat), "allowed_users": ",".join(users)})
            db.kv_del(f"tg_setup:{nonce}")
            audit(request, "plugin.telegram_setup",
                  f"connected chat {chat} (user {uid}) for @{rec.get('bot', '?')}")
            db.event("info", "plugin",
                     f"Telegram connected via setup wizard: chat {chat}, "
                     f"user {uid}, bot @{rec.get('bot', '?')}")
            return RedirectResponse(
                PANEL + f"/plugins?msg=Telegram+connected:+chat+{chat}+added+to+the+plugin+config",
                status_code=302)
        rec["offset"] = offset
        db.kv_set(f"tg_setup:{nonce}", json.dumps(rec))
    except ValueError as exc:
        err = str(exc)[:160]
    return _setup_page(request, "wait", bot=rec.get("bot", ""), nonce=nonce,
                       ttl_min=config.TG_SETUP_NONCE_TTL_MIN, err=err)


@router.post("/plugins/telegram-setup/start")
async def telegram_setup_start(request: Request):
    form = await form_of(request)
    token = (form.get("token") or "").strip()
    if not db.one("SELECT 1 FROM plugins WHERE name=?", [TG_SETUP]):
        return _setup_page(request, "form",
                           err="telegram-approval is not discovered yet — drop it into the plugins folder and rescan")
    if not token:
        return _setup_page(request, "form", err="Paste the BotFather token first")
    try:
        me = _tg_api("getMe", token) or {}
        bot = me.get("username") or ""
        if not bot:
            raise ValueError("getMe returned no username")
    except ValueError as exc:
        return _setup_page(request, "form",
                           err=f"Telegram rejected the token: {str(exc)[:160]}")
    try:
        manager.set_secret(TG_SETUP, "bot_token", token)
    except ValueError as exc:
        return _setup_page(request, "form", err=str(exc))
    nonce = pysecrets.token_urlsafe(8)
    db.kv_set(f"tg_setup:{nonce}", json.dumps(
        {"bot": bot, "offset": 0, "created": time.time()}))
    audit(request, "plugin.telegram_setup", f"token validated, bot @{bot}")
    return RedirectResponse(PANEL + f"/plugins/telegram-setup?state={nonce}", status_code=302)


@router.post("/plugins/telegram-setup/cancel")
async def telegram_setup_cancel(request: Request):
    nonce = (await form_of(request)).get("nonce", "")
    if nonce:
        db.kv_del(f"tg_setup:{nonce}")
    audit(request, "plugin.telegram_setup", "cancelled")
    return RedirectResponse(PANEL + "/plugins/telegram-setup", status_code=302)
