"""TarelGo AIA 1.8.2 — the welcome tour: the door that meets the owner.

The first-run tutorial runs ONCE, right after the admin account exists and
the very first login lands on the Command Deck. Order is deliberate:

  Step 1  Meet the pride (AIA / AIKI / NEURO, one screen, no jargon).
  Step 2  Give the pride a mind — THE primary setting. The catalog grid is
          ordered by the owner's priority: the CN cloud tier first (DeepSeek
          — the key already bought, z.ai — GLM), then the LOCAL host with
          one-click server presets (Ollama / LM Studio / llama.cpp / vLLM),
          then the global flavors, then the universal CUSTOM slot for any
          OpenAI-compatible endpoint. Configured and TESTED live before
          anything else in the panel matters.
  Step 3  The map of the ship — every page in two lines.
  Step 4  The first hunt — create an AIKI, add a connect, run a task.

The tour never locks the owner out: it bounces exactly once (kv tour_seen /
tour_done), then degrades to a banner on the Deck, and can be reopened any
time from Settings or /welcome. Every POST here is session + CSRF guarded
by the kernel Guard like the rest of the panel.
"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import crypto, db
from ..engine import provider_health, providers
from .app import PANEL, audit, form_of, render
from .provider_catalog import CATALOG

router = APIRouter()

_NAMES = provider_health.NAMES
_MODEL_CAP = provider_health.MAX_MODEL_LEN


def _tour_state() -> dict:
    return {"seen": db.kv_get("tour_seen", "") == "1",
            "done": db.kv_get("tour_done", "") == "1"}


@router.get("/welcome")
def welcome(request: Request):
    """The tour page. Reopening later always works; the first open marks
    tour_seen so the one-time bounce from the Deck fires exactly once."""
    state = _tour_state()
    if not state["done"] and not state["seen"]:
        db.kv_set("tour_seen", "1")
    start = request.query_params.get("step", "")
    start_step = int(start) if start.isdigit() and 1 <= int(start) <= 4 else 1
    return render(request, "welcome.html", {
        "tour": _tour_state(),
        "llm": provider_health.snapshot(),
        "spend": provider_health.spend(),
        "budget": provider_health.budget(),
        "llm_rows": _rows_for_tour(),
        "catalog_rows": _catalog_render_rows(),
        "start_step": start_step,
    })


def _catalog_render_rows() -> list[dict]:
    """Catalog rows pre-rendered for the tour grid: the stored state rides
    along (the card that already heads the chain gets its 'on duty' badge,
    a configured card shows its last probe)."""
    snap = provider_health.snapshot()
    provs = snap.get("providers") or {}
    active = snap.get("active") or ""
    rows = []
    for row in _rows_for_tour():
        card = dict(CATALOG.get(row["name"]) or {})
        if not card:
            continue
        card["name"] = row["name"]
        card["ready"] = row["key_ok"]
        card["check_status"] = row["check_status"]
        card["check_ms"] = row["check_ms"]
        card["is_active"] = row["name"] == active
        card["status_hint"] = row["status_hint"]
        card["check_detail"] = row["check_detail"]
        bal = (provs.get(row["name"]) or {}).get("balance")
        card["balance_str"] = provider_health.fmt_balance(bal) if bal else ""
        rows.append(card)
    return rows


def _rows_for_tour() -> list[dict]:
    """Same rows the Settings page shows, reused so the tour and the
    Settings table can never drift apart."""
    from .routes_ops import _llm_rows
    return _llm_rows()


@router.post("/welcome/provider")
async def welcome_provider(request: Request):
    """Save the provider picked in the tour (kind + model + key + optional
    base). Same kv storage the Settings page uses — the tour and Settings
    stay one source of truth; overrides win over .env with no restart.
    v1.8.2: the CN tier + the custom slot joined; custom REQUIRES a base
    URL and a model (it has no vendor default), the cloud kinds may point
    at a self-hosted proxy via the base field."""
    form = await form_of(request)
    kind = (form.get("kind") or "").strip()
    card = CATALOG.get(kind)
    if kind not in _NAMES or not card:
        return RedirectResponse(PANEL + "/welcome?step=2&err=Unknown+provider",
                                status_code=302)
    model = (form.get("model") or "").strip()[:_MODEL_CAP]
    key = (form.get("key") or "").strip()
    base = (form.get("base") or "").strip()

    # base URL: required in the form for local hosts and the custom slot
    # (it IS the configuration there), optional for the cloud kinds (the
    # vendor default rules unless the owner points at a self-hosted proxy)
    if card.get("needs_base") and not base:
        if kind == "local":
            return RedirectResponse(
                PANEL + "/welcome?step=2&err=A+base+URL+is+required+for+a+local+host",
                status_code=302)
        return RedirectResponse(
            PANEL + "/welcome?step=2&err=Custom+provider+needs+a+base+URL",
            status_code=302)
    if base:
        good = providers.valid_base(base)
        if not good:
            return RedirectResponse(
                PANEL + "/welcome?step=2&err=Base+URL+must+be+https+or+a+loopback+http+address",
                status_code=302)
        db.kv_set(f"llm_{kind}_base", good)
    # API key: every cloud kind needs one; local needs none; custom may be
    # a keyless gateway
    if card["region"] not in ("local", "custom") and not key:
        return RedirectResponse(
            PANEL + "/welcome?step=2&err=An+API+key+is+required+for+" + kind,
            status_code=302)
    # model: optional for the catalog kinds (vendor default stands), required
    # for the custom slot on first save
    if model:
        db.kv_set(f"llm_{kind}_model", model)
    elif kind == "custom" and not db.kv_get("llm_custom_model", ""):
        return RedirectResponse(
            PANEL + "/welcome?step=2&err=Custom+provider+needs+a+model+id",
            status_code=302)
    if key:
        db.kv_set(f"llm_{kind}_key", crypto.encrypt(key))

    audit(request, "welcome.provider", f"{kind} configured from the tour")
    db.event("info", "welcome",
             f"LLM provider '{kind}' configured from the welcome tour — the lamp goes live")
    # go straight to the live result: refresh once so the lamp is green NOW
    try:
        provider_health.refresh_sync(kind)
    except Exception:  # noqa: BLE001 — the tour must never crash on a bad endpoint
        pass
    return RedirectResponse(PANEL + "/welcome?step=2&msg=Provider+saved+-+the+lamp+shows+the+live+state",
                            status_code=302)


@router.post("/welcome/test")
async def welcome_test(request: Request):
    """AJAX door of the tour: probe a provider with the values TYPED in the
    form (test before save). Nothing is persisted here. JSON response."""
    form = await form_of(request)
    kind = (form.get("kind") or "").strip()
    if kind not in _NAMES:
        return JSONResponse({"ok": False, "status": "down",
                             "detail": "unknown provider"})
    conf = providers.conf_for(kind) or {}
    model = (form.get("model") or "").strip()[:_MODEL_CAP]
    key = (form.get("key") or "").strip()
    base = (form.get("base") or "").strip()
    if model:
        conf["model"] = model
    if key:
        conf["key"] = key
    if base:
        good = providers.valid_base(base)
        if not good:
            return JSONResponse({"ok": False, "status": "down",
                                 "detail": "base URL must be https or a loopback http address"})
        conf["base"] = good
    elif kind == "custom" and not conf.get("base"):
        return JSONResponse({"ok": False, "status": "down",
                             "detail": "a base URL is required for a custom provider"})
    elif kind == "local" and not conf.get("base"):
        return JSONResponse({"ok": False, "status": "down",
                             "detail": "a base URL is required for a local host"})
    res = provider_health.probe(kind, conf)
    return JSONResponse({"ok": res["status"] == "ok", "status": res["status"],
                         "latency_ms": res["latency_ms"], "detail": res["detail"],
                         "balance": res.get("balance")})


@router.post("/welcome/done")
async def welcome_done(request: Request):
    """Finish (or skip) the tour — the banner on the Deck goes away."""
    form = await form_of(request)
    skipped = (form.get("skip") or "") == "1"
    db.kv_set("tour_done", "1")
    audit(request, "welcome.done", "skipped" if skipped else "completed")
    db.event("info", "welcome",
             "Welcome tour skipped — the banner stays hidden; the tour reopens from Settings"
             if skipped else "Welcome tour completed — the pride is yours")
    return RedirectResponse(PANEL + "/dashboard?msg=Welcome+aboard", status_code=302)
