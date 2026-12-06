"""TarelGo AIA — Plugins page: discovery, enable/disable, plugin secrets.

Everything here is admin-only (the whole panel is) and CSRF-protected.
Every mutation lands in the audit log. Secrets are stored Fernet-encrypted
under a plugin-only namespace and shown masked; a plugin decrypts its own
secret only at the moment it calls ctx.secret().
"""
import json

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from .. import config, db
from ..plugins import manager
from .app import PANEL, audit, form_of, render

router = APIRouter()

BADGE = {"loaded": "green", "degraded": "amber", "error": "red",
         "discovered": "grey"}


def _plugin_rows() -> list[dict]:
    rows = db.q("SELECT * FROM plugins ORDER BY name")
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
        })
    return out


@router.get("/plugins")
def plugins_page(request: Request):
    return render(request, "plugins.html", {
        "rows": _plugin_rows(),
        "plugins_on": config.PLUGINS_ON,
        "plugins_dir": str(config.PLUGINS_DIR),
        "api_version": config.PLUGIN_API_VERSION,
        "hook_timeout": config.PLUGIN_HOOK_TIMEOUT_S,
        "action_timeout": config.PLUGIN_ACTION_TIMEOUT_S,
    })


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
