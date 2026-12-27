"""TarelGo AIA 1.8.2 — the LLM health lamp + token budget + the CN tier.

The Command Deck's first tile and the topbar lamp answer the two questions
the owner actually cares about, on every page, at a glance:

  1. Can the pride think RIGHT NOW?  — one live probe of the provider that
     heads the OR-chain (reachability + latency + a human error line).
  2. What does it cost and what is left? — tokens spent locally (the runs
     table is the source of truth), the remaining balance where the
     provider exposes one (DeepSeek /user/balance prints CNY/USD; OpenRouter
     /api/v1/key returns usage/limit in credits; local servers are free by
     definition) and the owner's own monthly token budget (kv
     llm_budget_tokens: "left" = budget minus the last 30 days of spend).

v1.8.2 (dragon-lamp): the probe roster grew from 4 to 10 — the CN tier
(DeepSeek, z.ai/GLM, Qwen/DashScope, Moonshot/Kimi), OpenAI and the
universal custom slot joined local, gemini, groq and openrouter. Probe
routing per provider:

  - DeepSeek: GET /models, then GET /user/balance for the ledger;
  - OpenRouter: the key ledger /api/v1/key (credits);
  - local / groq / qwen / moonshot / openai: GET <models> (each vendor's
    own path);
  - zai / custom: GET /models first, and when the vendor does not serve
    one (404/405) an honest 1-token chat ping — the only probe that proves
    the WHOLE path (key + model + completions) end to end.

Design rules:
  - Page renders NEVER block on the network. `snapshot()` reads the cached
    kv JSON; when it is stale a daemon thread refreshes it in the
    background (one at a time — a stampede of page loads cannot turn into
    a probe storm against the providers).
  - `refresh_sync()` is the only synchronous path (the "Test now" button
    and the welcome-tour live check), capped by PROBE_TIMEOUT_SEC.
  - Secrets never reach the UI: probe errors are scrubbed of URLs (the
    Gemini key rides the query string) and no key/value ever enters the
    snapshot.
  - Probe targets are validated like every other outbound door in the
    kernel (providers.valid_base): https for anything remote, plain http
    only for loopback LLM servers, the cloud-metadata address refused.
"""
import json
import re
import threading
import time

import httpx

from .. import config
from . import providers

HEALTH_KEY = "llm_health"          # kv key holding the cached snapshot JSON
HEALTH_TTL_SEC = 60                # cache age before a background refresh
PROBE_TIMEOUT_SEC = 8              # hard cap for one synchronous probe
MAX_MODEL_LEN = 120

_probe_lock = threading.Lock()     # one live probe at a time
_refresh_lock = threading.Lock()
_refreshing = False

# canonical provider order of the OR-chain (same names everywhere).
# v1.8.2: the CN tier first — DeepSeek, z.ai — then local, the global
# flavors, Qwen / Moonshot / OpenAI and the universal custom slot.
NAMES = ("deepseek", "zai", "local", "gemini", "groq", "openrouter",
         "qwen", "moonshot", "openai", "custom")

# per-provider model-list path for the cheap probes (None = vendor serves
# no reliable listing — the chat-ping fallback decides).
MODELS_PATH = {
    "local": "/v1/models",
    "groq": "/openai/v1/models",
    "openai": "/models",
    "qwen": "/models",
    "moonshot": "/models",
    "zai": "/models",
    "custom": "/models",
}


# ------------------------------------------------------------------ helpers
def _scrub(text: str) -> str:
    """Strip anything that could carry a secret out of an error line."""
    msg = re.sub(r"https?://\S+", "<url>", str(text))
    msg = re.sub(r"(?i)(api[_-]?key|key|token)[=:]\S+", r"\1=<hidden>", msg)
    return msg[:200]


def valid_base(url: str) -> str | None:
    """Public alias — the single validator lives in providers.valid_base."""
    return providers.valid_base(url)


def spend() -> dict:
    """Token accounting from the local runs table (the honest source: every
    run already records the tokens its provider answers burned). Four
    literal queries — nothing user-shaped ever reaches the SQL layer."""
    out = {"h24": 0, "d7": 0, "d30": 0, "all": 0}
    try:
        from .. import db
        for key, sql in (
            ("h24", "SELECT COALESCE(SUM(tokens),0) t FROM runs "
                    "WHERE started_at >= datetime('now','localtime','-1 day')"),
            ("d7", "SELECT COALESCE(SUM(tokens),0) t FROM runs "
                   "WHERE started_at >= datetime('now','localtime','-7 day')"),
            ("d30", "SELECT COALESCE(SUM(tokens),0) t FROM runs "
                    "WHERE started_at >= datetime('now','localtime','-30 day')"),
            ("all", "SELECT COALESCE(SUM(tokens),0) t FROM runs"),
        ):
            row = db.one(sql)
            out[key] = int(row["t"]) if row else 0
    except Exception:  # noqa: BLE001 — the lamp must never break a page
        pass
    return out


def budget() -> dict:
    """v1.8.2 — the owner's monthly token budget (kv llm_budget_tokens,
    0 = off). "left" counts against the rolling 30-day spend, the same
    window providers bill monthly in practice. Never raises."""
    try:
        from .. import db
        raw = db.kv_get("llm_budget_tokens", "").strip()
        limit = int(raw) if raw.isdigit() else 0
    except Exception:  # noqa: BLE001
        limit = 0
    if limit <= 0:
        return {"limit": 0, "left": 0, "used30": 0, "on": False}
    sp = spend()
    return {"limit": limit, "left": max(0, limit - sp["d30"]),
            "used30": sp["d30"], "on": True}


def fmt_balance(bal: dict | None) -> str:
    """One short human line for the tile: '6.80 $ left' / '3.20 $ used'."""
    if not isinstance(bal, dict):
        return ""
    unit = bal.get("unit") or ""
    if bal.get("remaining") is not None:
        return f"{bal['remaining']:.2f} {unit} left".strip()
    if bal.get("used") is not None:
        return f"{bal['used']:.2f} {unit} used".strip()
    return ""


def lamp_class(snap: dict) -> str:
    """CSS class of the LED for a snapshot: on / warn / stop / off."""
    st = (snap or {}).get("status")
    if st == "ok":
        return "on"
    if st == "checking":
        return "warn"
    if st == "no_provider":
        return "off"
    return "stop"


# ------------------------------------------------------------------ probes
def _classify(code: int) -> str:
    if code == 200:
        return "ok"
    if code in (401, 403):
        return "auth_failed"
    if code == 429:
        return "rate_limited"
    return "down"


def _probe_local(conf: dict, client: httpx.Client) -> tuple[str, dict | None, int]:
    url = conf["base"].rstrip("/") + "/v1/models"
    headers = {"Authorization": f"Bearer {conf['key']}"} if conf.get("key") else {}
    r = client.get(url, headers=headers)
    detail = "local server answered"
    if r.status_code == 200:
        try:
            n = len(r.json().get("data") or [])
            if n:
                detail = f"local server answers · {n} model(s) listed"
        except ValueError:
            pass
    return detail, None, r.status_code


def _float_of(v) -> float | None:
    """Tolerant float parse for vendor ledger strings ('110.00')."""
    try:
        f = float(v)
        return f if f == f else None  # NaN guard
    except (TypeError, ValueError):
        return None


def _probe_deepseek(conf: dict, client: httpx.Client) -> tuple[str, dict | None, int]:
    """v1.8.2 — DeepSeek: the models list proves the key, then the
    /user/balance ledger prints what is LEFT (CNY or USD) straight on the
    lamp — the owner bought the key, the panel shows the change."""
    url = conf["base"].rstrip("/") + "/models"
    headers = {"Authorization": f"Bearer {conf['key']}"}
    r = client.get(url, headers=headers)
    detail = "endpoint answered"
    bal = None
    if r.status_code == 200:
        try:
            n = len(r.json().get("data") or [])
            if n:
                detail = f"endpoint answers · {n} model(s) visible"
        except ValueError:
            pass
        try:
            rb = client.get(conf["base"].rstrip("/") + "/user/balance",
                            headers=headers)
            if rb.status_code == 200:
                infos = (rb.json() or {}).get("balance_infos") or []
                if infos and isinstance(infos[0], dict):
                    total = _float_of(infos[0].get("total_balance"))
                    cur = str(infos[0].get("currency") or "").strip()[:8]
                    if total is not None:
                        bal = {"remaining": total, "unit": cur}
                        detail += f" · {total:.2f} {cur} left".rstrip()
        except Exception:  # noqa: BLE001 — the ledger is a bonus, not a gate
            pass
    return detail, bal, r.status_code


def _probe_chat_ping(conf: dict, client: httpx.Client) -> tuple[str, dict | None, int]:
    """v1.8.2 — the honest fallback for vendors without a model list
    (z.ai, custom gateways): a 1-token chat completion. Costs a token or
    two, proves the WHOLE path — base, key, model, completions."""
    url = conf["base"].rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {conf['key']}"} if conf.get("key") else {}
    body = {"model": conf.get("model") or "",
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1, "stream": False}
    r = client.post(url, headers=headers, json=body)
    detail = "tiny chat ping answered — key, model and completions all live"
    return detail, None, r.status_code


def _probe_gemini(conf: dict, client: httpx.Client) -> tuple[str, dict | None, int]:
    url = f"{conf['base'].rstrip('/')}/v1beta/models"
    r = client.get(url, params={"key": conf["key"]})
    detail = "endpoint answered"
    if r.status_code == 200:
        try:
            n = len(r.json().get("models") or [])
            if n:
                detail = f"endpoint answers · {n} model(s) visible"
        except ValueError:
            pass
    return detail, None, r.status_code


def _probe_openai_like(conf: dict, client: httpx.Client,
                       models_suffix: str) -> tuple[str, dict | None, int]:
    url = conf["base"].rstrip("/") + models_suffix
    headers = {"Authorization": f"Bearer {conf['key']}"} if conf.get("key") else {}
    r = client.get(url, headers=headers)
    detail = "endpoint answered"
    if r.status_code == 200:
        try:
            n = len(r.json().get("data") or [])
            if n:
                detail = f"endpoint answers · {n} model(s) visible"
        except ValueError:
            pass
    return detail, None, r.status_code


def _probe_openrouter(conf: dict, client: httpx.Client) -> tuple[str, dict | None, int]:
    """OpenRouter exposes the key ledger: usage + limit in credits ($)."""
    url = conf["base"].rstrip("/") + "/api/v1/key"
    headers = {"Authorization": f"Bearer {conf['key']}"}
    r = client.get(url, headers=headers)
    detail = "endpoint answered"
    bal = None
    if r.status_code == 200:
        try:
            data = (r.json() or {}).get("data") or {}
            used = data.get("usage")
            limit = data.get("limit")
            used_f = float(used) if isinstance(used, (int, float)) else None
            limit_f = float(limit) if isinstance(limit, (int, float)) else None
            if data.get("is_free_tier"):
                detail = "endpoint answers · free tier"
            if used_f is not None or limit_f is not None:
                bal = {"used": used_f, "limit": limit_f,
                       "remaining": (limit_f - used_f)
                       if (limit_f is not None and used_f is not None) else None,
                       "unit": "$"}
                if bal["remaining"] is not None:
                    detail = f"endpoint answers · {bal['remaining']:.2f} $ left"
                elif used_f is not None:
                    detail = f"endpoint answers · {used_f:.2f} $ used"
        except ValueError:
            pass
    return detail, bal, r.status_code


def probe(name: str, conf: dict | None = None) -> dict:
    """One live probe of one provider. Never raises; the returned dict is
    the per-provider block of the snapshot (no secrets inside).
    v1.8.2: the roster routes per vendor — the DeepSeek ledger, the
    OpenRouter credits, the model lists of local/groq/openai/qwen/moonshot
    and the models-then-chat-ping fallback for zai/custom."""
    out = {"ready": True, "status": "down", "latency_ms": 0,
           "detail": "", "balance": None, "checked_at": _now()}
    try:
        conf = conf or providers.conf_for(name)
    except Exception as exc:  # noqa: BLE001
        out.update(status="down", detail=_scrub(exc))
        return out
    if not name in NAMES:
        out.update(ready=False, status="down", detail="unknown provider")
        return out
    if not conf.get("key") and not (conf.get("no_key_required")
                                    and conf.get("base") and conf.get("model")):
        out.update(ready=False, status="down", detail="not configured — no key / base URL yet")
        return out
    base = providers.valid_base(conf.get("base") or "")
    if not base:
        out.update(ready=False, status="down",
                   detail="base URL missing or not allowed (https for remote, http only for loopback)")
        return out
    conf = dict(conf)
    conf["base"] = base

    t0 = time.time()
    try:
        with _probe_lock:
            with httpx.Client(timeout=PROBE_TIMEOUT_SEC, follow_redirects=True) as client:
                if name == "openrouter":
                    detail, bal, code = _probe_openrouter(conf, client)
                elif name == "gemini":
                    detail, bal, code = _probe_gemini(conf, client)
                elif name == "deepseek":
                    detail, bal, code = _probe_deepseek(conf, client)
                elif name in ("zai", "custom"):
                    # vendors without a guaranteed model list: try /models,
                    # fall through to the 1-token chat ping on 404/405
                    detail, bal, code = _probe_openai_like(
                        conf, client, MODELS_PATH.get(name, "/models"))
                    if code in (404, 405):
                        detail, bal, code = _probe_chat_ping(conf, client)
                elif name == "local":
                    detail, bal, code = _probe_local(conf, client)
                else:  # groq / openai / qwen / moonshot — vendor model lists
                    detail, bal, code = _probe_openai_like(
                        conf, client, MODELS_PATH.get(name, "/models"))
        status = _classify(code)
        if status != "ok":
            detail = f"HTTP {code} — {detail}" if detail else f"HTTP {code}"
            bal = None
        out.update(status=status, latency_ms=int((time.time() - t0) * 1000),
                   detail=detail, balance=bal)
    except httpx.HTTPStatusError as exc:
        out.update(latency_ms=int((time.time() - t0) * 1000),
                   status=_classify(exc.response.status_code),
                   detail=f"HTTP {exc.response.status_code}")
    except Exception as exc:  # noqa: BLE001 — a failed probe is a lamp state
        out.update(latency_ms=int((time.time() - t0) * 1000),
                   status="down", detail=_scrub(exc) or type(exc).__name__)
    return out


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ------------------------------------------------------------------ snapshot
def _empty_snapshot() -> dict:
    return {"epoch": 0, "checked_at": "", "status": "checking", "ok": False,
            "active": "", "model": "", "latency_ms": 0,
            "detail": "warming up — the first probe runs in the background",
            "providers": {}, "spend": spend(), "balance": None,
            "budget": budget()}


def _parse(raw: str) -> dict | None:
    if not raw:
        return None
    try:
        snap = json.loads(raw)
        return snap if isinstance(snap, dict) else None
    except ValueError:
        return None


def _read_cache() -> dict | None:
    try:
        from .. import db
        return _parse(db.kv_get(HEALTH_KEY, ""))
    except Exception:  # noqa: BLE001
        return None


def _write_cache(snap: dict) -> None:
    try:
        from .. import db
        db.kv_set(HEALTH_KEY, json.dumps(snap, separators=(",", ":")))
    except Exception:  # noqa: BLE001
        pass


def _active_chain(ready: list[str]) -> tuple[str, dict]:
    """Who heads the OR-chain right now — mirrors the ask() walk."""
    for name in config.PROVIDER_ORDER:
        if name in ready:
            conf = providers.conf_for(name) or {}
            return name, conf
    return "", {}


def refresh_sync(only: str | None = None) -> dict:
    """Live refresh (synchronous, capped). `only` probes ONE provider and
    merges it into the cached snapshot — the 'Test now' button path."""
    snap = _read_cache() or _empty_snapshot()
    targets = [only] if only in NAMES else list(NAMES)
    ready: list[str] = []
    for name in targets:
        res = probe(name)
        snap.setdefault("providers", {})[name] = res
        if res["status"] == "ok":
            ready.append(name)
    # recompute the headline from the full chain, not just the probed one
    all_ready = [n for n in config.PROVIDER_ORDER
                 if (snap.get("providers", {}).get(n, {}).get("status") == "ok")]
    if not all_ready and ready:
        all_ready = [n for n in targets if n in ready]
    active, conf = _active_chain(all_ready)
    if active:
        head = snap.get("providers", {}).get(active) or {}
        snap.update(status=head.get("status", "ok"), ok=head.get("status") == "ok",
                    active=active, model=(conf.get("model") or "")[:MAX_MODEL_LEN],
                    latency_ms=head.get("latency_ms", 0),
                    detail=head.get("detail", ""), balance=head.get("balance"))
    elif any((snap.get("providers") or {}).get(n, {}).get("ready") for n in targets):
        snap.update(status="down", ok=False, active="", model="",
                    latency_ms=0, balance=None,
                    detail="no provider in the chain answered the probe")
    else:
        snap.update(status="no_provider", ok=False, active="", model="",
                    latency_ms=0, balance=None,
                    detail="no provider configured — paste an API key or point at a local server")
    snap["spend"] = spend()
    snap["budget"] = budget()
    snap["epoch"] = time.time()
    snap["checked_at"] = _now()
    _write_cache(snap)
    return _enrich(snap)


def _bg_refresh() -> None:
    global _refreshing
    if not _refresh_lock.acquire(blocking=False):
        return
    try:
        try:
            refresh_sync()
        except Exception:  # noqa: BLE001 — the lamp never kills a page
            pass
    finally:
        _refreshing = False
        _refresh_lock.release()


def _enrich(snap: dict) -> dict:
    """Derived, display-ready fields (never stored in the cache): the LED
    class, the one-line balance and the budget-left line the tiles render
    directly."""
    snap["lamp"] = lamp_class(snap)
    snap["balance_str"] = fmt_balance(snap.get("balance"))
    bud = budget()
    snap["budget"] = bud
    snap["budget_str"] = (f"{bud['left']} tok left" if bud["on"] else "")
    return snap


def snapshot() -> dict:
    """The render-safe snapshot: cache first, network never on the page
    path. A stale snapshot comes back immediately while a background
    daemon refreshes it for the NEXT page load."""
    snap = _read_cache()
    stale = snap is None or (time.time() - (snap.get("epoch") or 0)) > HEALTH_TTL_SEC
    if stale:
        global _refreshing
        if not _refreshing:
            _refreshing = True
            threading.Thread(target=_bg_refresh, name="llm-lamp-refresh",
                             daemon=True).start()
        if snap is None:
            snap = _empty_snapshot()
    if not isinstance(snap.get("spend"), dict):
        snap["spend"] = spend()
    snap["budget"] = budget()
    return _enrich(snap)


def reset_cache() -> None:
    """Tests: drop the cached snapshot."""
    try:
        from .. import db
        db.kv_del(HEALTH_KEY)
    except Exception:  # noqa: BLE001
        pass
