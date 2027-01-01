# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — diagnostics-dashboard plugin v1.0.0 (Plugin API 2.x, free pack).

The aggregator. Does not duplicate the logic of net-doctor and tarelgo-logs —
calls their READY-MADE actions through the kernel primitive for calling other
plugins' actions (ctx.action_call, with fallbacks to the call_action /
plugin_action names) and merges the result into four cards:

  dash_overview    network (net_report) + logs (log_health + log_stats) +
                   providers (llm_ping for each) -> ONE JSON:
                   {network, logs, providers, partial, warnings,
                    generated_at}. A dependency is unavailable — that is
                   partial + warnings: ["net-doctor unavailable"], NOT a
                   crash.
  dash_providers   llm_ping for each name in dash_providers_list ->
                   [{name, status, latency_ms}].
  dash_errors      log_search({"query": dash_errors_query}) over the
                   dash_errors_minutes window — the latest errors by time.
  dash_health      ok / degraded / down + the dependency map: ok = both
                   alive, degraded = partially, down = no call primitive
                   or neither dependency answers.

Design, per the spec:
  - Both dependencies are disabled by default — the plugin MUST live with
    partial availability too: fail-degraded instead of fail-closed where it
    is a card, and fail-closed where it is the plugin itself (the kernel's
    on_failure).
  - Cache on dash_cache_ttl_sec (30 s) — a dashboard polled by the panel
    every five seconds must not hammer the dependencies.
  - dash_timeout_sec (10 s) — the call budget: a slow call is marked
    degraded in the card (the kernel decides the hard timeout).
  - auto_enable_dependencies (FALSE by default): on load, try to enable
    net-doctor and tarelgo-logs through the kernel's pride right; a refusal
    or a missing right is only a warning, never a silent flip.
  - Stores no secrets, has no network of its own (permissions.network: []).
  - The result and errors of every call go to the security-audit
    (data/plugins/diagnostics-dashboard/audit.jsonl).

The branding, in the pack tradition — a couple of tarelgo_* variables:
  TARELGO             the brand hub (log tag, event namespace custom.tarelgo.
                      dash.*, the JSONL audit trail)
  TARELGO_DASH_STAMP  "tarelgo:diagnostics-dashboard:v1" — the greppable
                      stamp on every audit line

The intended Trail (see README):

    dash_health → IF degraded → dash_overview → notify_admin
    → ELSE dash_providers (the panel's morning status)

The plugin is stdlib-only, ships disabled (default_on: false), and treats
every dependency as a guest: if the guest did not arrive — the table is
still laid.
"""
from __future__ import annotations

import json
import re
import time

PLUGIN_NAME = "diagnostics-dashboard"
PLUGIN_VERSION = "1.0.0"
BRAND = "tarelgo"

TARELGO_DASH_STAMP = f"{BRAND}:{PLUGIN_NAME}:v1"

NET_DOCTOR = "net-doctor"
TARELGO_LOGS = "tarelgo-logs"
NET_ACTIONS = ("net_report", "llm_ping", "net_dns_check", "net_probe")
LOG_ACTIONS = ("log_health", "log_stats", "log_search", "log_export")
CALL_ATTRS = ("action_call", "call_action", "plugin_action")

HEALTH_MAX = 5000
CARD_MAX = 6000
TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2})")


def _clip(value, limit: int) -> str:
    value = str(value or "")
    return value if len(value) <= limit else value[:limit]


def _clip_obj(data, limit: int) -> dict:
    try:
        return data if len(json.dumps(data, ensure_ascii=False)) <= limit else {"clipped": True}
    except Exception:
        return {}


def _as_bool(value, default: bool = False) -> bool:
    if value is None or str(value).strip() == "":
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------
# The brand hub — the single most important plugin variable (pack tradition)
# ---------------------------------------------------------------------------
class TarelgoHub:
    """Tarelgo brand hub: kernel context, brand constants, the dash cache,
    the dependency map and the JSONL audit trail."""

    def __init__(self, plugin: str) -> None:
        self.ctx = None
        self.brand = BRAND
        self.plugin = plugin
        self.event_ns = f"custom.{BRAND}.dash"    # custom.tarelgo.dash.*
        self.log_tag = f"[{BRAND}:{plugin}]"      # [tarelgo:diagnostics-dashboard]
        self.deps = {NET_DOCTOR: "unknown", TARELGO_LOGS: "unknown"}
        self.cache = {}                           # action -> {"ts": ..., "card": ...}
        self.slow_calls = 0
        self.stats = {"overview": 0, "providers": 0, "errors": 0, "health": 0,
                      "cache_hits": 0, "auto_enabled": 0, "auto_refused": 0}

    def bind(self, ctx) -> None:
        self.ctx = ctx

    def cfg(self, key: str, default: str = "") -> str:
        try:
            value = self.ctx.config(key)
        except Exception:  # noqa: BLE001
            value = None
        if value is None or str(value).strip() == "":
            return default
        return str(value).strip()

    def cfg_int(self, key: str, default: int, lo: int, hi: int) -> int:
        try:
            value = int(float(self.cfg(key, str(default))))
        except Exception:  # noqa: BLE001
            value = default
        return max(lo, min(hi, value))

    def cfg_bool(self, key: str, default: bool = False) -> bool:
        return _as_bool(self.cfg(key, "true" if default else ""), default)

    def log(self, level: str, msg: str) -> None:
        try:
            self.ctx.log(level, f"{self.log_tag} {msg}")
        except Exception:  # noqa: BLE001
            pass

    def audit(self, event: str, **fields) -> dict:
        record = {"ts": _now_iso(), "origin": self.brand, "plugin": self.plugin,
                  "stamp": TARELGO_DASH_STAMP, "event": event}
        record.update(fields)
        try:
            with open(self.ctx.data_path("audit.jsonl"), "a",
                      encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001 — audit degrades to the event bell
            pass
        return record

    def emit(self, name: str, data: dict) -> None:
        try:
            if self.ctx is not None and hasattr(self.ctx, "event_emit"):
                self.ctx.event_emit(f"{self.event_ns}.{name}",
                                    _clip_obj(data, CARD_MAX))
        except Exception:  # noqa: BLE001 — the bus is sugar, never the path
            pass

    # -- the action-call primitive (dependency bridge) --------------------------
    def call(self, action: str, params: dict) -> dict:
        """Call another plugin's action through the kernel primitive. Returns
        {ok, data|error, ms} — never raises (fail-degraded by design)."""
        for attr in CALL_ATTRS:
            fn = getattr(self.ctx, attr, None)
            if not callable(fn):
                continue
            t0 = time.time()
            try:
                res = fn(action, params)
            except Exception as exc:  # noqa: BLE001 — a dead dependency is data
                return {"ok": False, "error": f"{type(exc).__name__}: {_clip(exc, 200)}",
                        "ms": int((time.time() - t0) * 1000)}
            ms = int((time.time() - t0) * 1000)
            if ms > self.cfg_int("dash_timeout_sec", 10, 1, 300) * 1000:
                self.slow_calls += 1
                return {"ok": True, "data": res, "ms": ms, "slow": True}
            return {"ok": True, "data": res, "ms": ms}
        return {"ok": False,
                "error": "no action-call primitive in this kernel "
                         "(ctx.action_call / call_action / plugin_action)",
                "ms": 0}

    # -- the dash cache ----------------------------------------------------------
    def cache_get(self, action: str):
        ttl = self.cfg_int("dash_cache_ttl_sec", 30, 0, 3600)
        if ttl == 0:
            return None
        entry = self.cache.get(action)
        if entry and time.time() - entry["ts"] <= ttl:
            self.stats["cache_hits"] += 1
            return entry["card"]
        return None

    def cache_put(self, action: str, card: dict) -> None:
        self.cache[action] = {"ts": time.time(), "card": card}


TARELGO = TarelgoHub(PLUGIN_NAME)


# ---------------------------------------------------------------------------
# Dependency helpers — each one fail-degraded
# ---------------------------------------------------------------------------
def _dep_data(result: dict):
    """Unwrap the tuple (ok, payload) or dict the kernel may hand back."""
    if isinstance(result, tuple) and len(result) == 2:
        ok, payload = result
        return bool(ok), payload
    if isinstance(result, dict) and "ok" in result and "payload" in result:
        return bool(result["ok"]), result["payload"]
    return True, result


def _call_dep(action: str, params: dict) -> dict:
    """One dependency action -> {available, data|error, ms, slow?}."""
    res = TARELGO.call(action, params)
    if not res.get("ok"):
        return {"available": False, "error": res.get("error"), "ms": res.get("ms", 0)}
    ok, payload = _dep_data(res.get("data"))
    out = {"available": bool(ok), "ms": res.get("ms", 0)}
    if not ok:
        out["error"] = _clip(payload, HEALTH_MAX)
    else:
        out["data"] = payload
    if res.get("slow"):
        out["slow"] = True
    return out


def _probe_deps() -> None:
    """on_load probe: one light attempt — unavailability is a status, not a crash."""
    for dep, act in ((NET_DOCTOR, "net_report"), (TARELGO_LOGS, "log_health")):
        call = _call_dep(act, {"probe": True})
        if call["available"]:
            TARELGO.deps[dep] = "available"
        else:
            err = str(call.get("error") or "")
            TARELGO.deps[dep] = ("no-call-primitive"
                                 if "primitive" in err else "unavailable")
    if TARELGO.cfg_bool("dash_auto_enable_dependencies", False):
        _auto_enable()


def _auto_enable() -> None:
    """pride control, API 2.2: try to enable the dependencies; a refusal is a warning."""
    for dep in (NET_DOCTOR, TARELGO_LOGS):
        if TARELGO.deps[dep] == "available":
            continue
        done = False
        for attr in ("plugin_enable", "pride_control", "pride_enable"):
            fn = getattr(TARELGO.ctx, attr, None)
            if callable(fn):
                try:
                    fn(dep)
                    TARELGO.stats["auto_enabled"] += 1
                    TARELGO.audit("deps.auto_enabled", dep=dep, via=attr)
                    TARELGO.log("info", f"auto-enabled {dep} via {attr}")
                    done = True
                except Exception as exc:  # noqa: BLE001
                    TARELGO.stats["auto_refused"] += 1
                    TARELGO.audit("deps.auto_refused", dep=dep,
                                  error=_clip(str(exc), 200))
                break
        if not done:
            TARELGO.log("warn", f"cannot auto-enable {dep} — enable the plugin "
                                f"manually on the Plugins page for the full picture")


def _warnings_for(missing: list) -> list:
    out = [f"{dep} unavailable" for dep in missing]
    if "no-call-primitive" in [TARELGO.deps[d] for d in missing]:
        out.append("no action-call primitive in this kernel — enable the dependencies "
                   "and check the ctx.action_call primitive")
    return out


# ---------------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------------
def dash_overview(params, run_ctx=None):
    cached = TARELGO.cache_get("overview")
    if cached is not None and not params.get("refresh"):
        TARELGO.audit("cache.hit", action="overview")
        return True, cached
    show_partial = TARELGO.cfg_bool("dash_show_partial", True)
    net = _call_dep("net_report", {"probe": bool(params.get("probe"))})
    log_health = _call_dep("log_health", {})
    log_stats = _call_dep("log_stats", {})
    providers = _providers_impl(params)
    warnings, missing = [], []
    if not net["available"]:
        missing.append(NET_DOCTOR)
        warnings.append(f"net-doctor unavailable ({_clip(net.get('error'), 120)})")
    if not log_health["available"] and not log_stats["available"]:
        missing.append(TARELGO_LOGS)
        warnings.append(f"tarelgo-logs unavailable ({_clip(log_health.get('error'), 120)})")
    for name, call in ((NET_DOCTOR, net), (TARELGO_LOGS, log_health), (TARELGO_LOGS, log_stats)):
        if call.get("slow"):
            warnings.append(f"{name}: slow call ({call['ms']} ms > dash_timeout_sec)")
    if missing and not show_partial:
        return False, ("dependencies unavailable: " + ", ".join(missing) +
                       " — enable them or set dash_show_partial=true")
    card = {
        "network": net.get("data") if net["available"] else None,
        "logs": {"health": log_health.get("data"), "stats": log_stats.get("data")}
        if log_health["available"] or log_stats["available"] else None,
        "providers": providers,
        "deps": dict(TARELGO.deps),
        "partial": bool(missing),
        "warnings": warnings,
        "generated_at": _now_iso(),
        "stamp": TARELGO_DASH_STAMP,
    }
    for dep in missing:
        if TARELGO.deps[dep] == "no-call-primitive":
            continue
        err = str(net.get("error") if dep == NET_DOCTOR else log_health.get("error") or "")
        TARELGO.deps[dep] = "no-call-primitive" if "primitive" in err else "unavailable"
    TARELGO.stats["overview"] += 1
    TARELGO.audit("dash.overview", partial=card["partial"], warnings=len(warnings))
    TARELGO.emit("overview", {"partial": card["partial"], "warnings": warnings})
    TARELGO.cache_put("overview", card)
    return True, card


def _providers_impl(params) -> list:
    names = [p.strip() for p in str(params.get("providers") or
                                    TARELGO.cfg("dash_providers_list",
                                                "openrouter,openai,anthropic")
                                    ).split(",") if p.strip()]
    out = []
    for name in names:
        res = _call_dep("llm_ping", {"provider": name})
        if res["available"]:
            data = res.get("data")
            if isinstance(data, tuple):
                data = data[1]
            entry = {"name": name, "status": "ok", "latency_ms": res["ms"]}
            if isinstance(data, dict):
                entry["status"] = _clip(data.get("status") or data.get("http_status") or "ok", 40)
                entry["latency_ms"] = data.get("latency_ms", res["ms"])
            out.append(entry)
        else:
            out.append({"name": name, "status": "no-reply",
                        "error": _clip(res.get("error"), 120)})
    return out


def dash_providers(params, run_ctx=None):
    cached = TARELGO.cache_get("providers")
    if cached is not None and not params.get("refresh"):
        TARELGO.audit("cache.hit", action="providers")
        return True, cached
    providers = _providers_impl(params)
    card = {"providers": providers,
            "all_ok": all(p.get("status") not in ("no-reply", "error")
                          for p in providers),
            "generated_at": _now_iso(), "stamp": TARELGO_DASH_STAMP}
    TARELGO.stats["providers"] += 1
    TARELGO.audit("dash.providers", count=len(providers))
    TARELGO.emit("providers", {"all_ok": card["all_ok"]})
    TARELGO.cache_put("providers", card)
    return True, card


def dash_errors(params, run_ctx=None):
    cached = TARELGO.cache_get("errors")
    if cached is not None and not params.get("refresh"):
        TARELGO.audit("cache.hit", action="errors")
        return True, cached
    minutes = TARELGO.cfg_int("dash_errors_minutes", 60, 1, 10080)
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - minutes * 60))
    query = str(params.get("query") or TARELGO.cfg("dash_errors_query", "ERROR"))
    res = _call_dep("log_search", {"query": query, "limit": params.get("limit") or 20})
    if not res["available"]:
        return False, (f"tarelgo-logs unavailable ({_clip(res.get('error'), 120)}) — "
                       f"enable the plugin for the full picture")
    data = res.get("data")
    if isinstance(data, tuple):
        data = data[1]
    entries = data.get("entries") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        entries = []
    kept = []
    for e in entries:
        ts = ""
        if isinstance(e, dict):
            ts = str(e.get("ts") or e.get("timestamp") or e.get("time") or "")
        else:
            m = TS_RE.search(str(e))
            ts = m.group(1) if m else ""
        if ts and str(ts)[:16] >= since[:16]:
            kept.append(e)
    card = {"since": since, "query": query, "count": len(kept), "entries": kept,
            "generated_at": _now_iso(), "stamp": TARELGO_DASH_STAMP}
    TARELGO.stats["errors"] += 1
    TARELGO.audit("dash.errors", count=len(kept), window_min=minutes)
    TARELGO.emit("errors", {"count": len(kept)})
    TARELGO.cache_put("errors", card)
    return True, card


def _dep_status(call: dict) -> str:
    """available / unavailable / no-call-primitive — from one probe result."""
    if call.get("available"):
        return "available"
    if "primitive" in str(call.get("error") or ""):
        return "no-call-primitive"
    return "unavailable"


def dash_health(params, run_ctx=None):
    net_probe = _call_dep("net_report", {"probe": True}) if params.get("probe") else None
    log_probe = _call_dep("log_health", {"probe": True}) if params.get("probe") else None
    if net_probe is not None:
        TARELGO.deps[NET_DOCTOR] = _dep_status(net_probe)
    if log_probe is not None:
        TARELGO.deps[TARELGO_LOGS] = _dep_status(log_probe)
    statuses = set(TARELGO.deps.values())
    if statuses == {"available"}:
        status = "ok"
    elif "available" in statuses or "unknown" in statuses:
        status = "degraded"
    else:
        status = "down"
    card = {"status": status, "deps": dict(TARELGO.deps),
            "slow_calls": TARELGO.slow_calls,
            "note": ("net-doctor and tarelgo-logs are disabled by default — "
                     "enable them on the Plugins page for the full picture"
                     if status != "ok" else None),
            "generated_at": _now_iso(), "stamp": TARELGO_DASH_STAMP}
    TARELGO.stats["health"] += 1
    TARELGO.audit("dash.health", status=status)
    TARELGO.emit("health", {"status": status})
    return True, card


# ---------------------------------------------------------------------------
# Kernel hooks
# ---------------------------------------------------------------------------
def on_load(ctx) -> None:
    TARELGO.bind(ctx)
    _probe_deps()
    ctx.log("info", f"{TARELGO.log_tag} v{PLUGIN_VERSION} loaded — deps: "
                    f"net-doctor {TARELGO.deps[NET_DOCTOR]}, tarelgo-logs "
                    f"{TARELGO.deps[TARELGO_LOGS]}, cache "
                    f"{TARELGO.cfg_int('dash_cache_ttl_sec', 30, 0, 3600)}s, "
                    f"partial cards {'ON' if TARELGO.cfg_bool('dash_show_partial', True) else 'OFF'}")


def on_unload(ctx) -> None:
    ctx.log("info", f"{TARELGO.log_tag} unloaded — stats {TARELGO.stats}")


def on_error(ctx, info) -> None:
    TARELGO.audit("plugin.error", info=_clip(str(info), 300))
