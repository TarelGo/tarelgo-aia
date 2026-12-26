"""diagnostics-dashboard offline tests: both deps up, one down, both down,
the no-primitive kernel, cache, providers, errors window, health map,
auto-enable."""
import json
import time

from conftest import NET_OK, LOG_HEALTH_OK, LOG_STATS_OK, LLM_OK, ok


def _tuples(ctx):
    ctx.handlers = {
        "net_report": lambda p: (True, {"net": "ok", "latency_ms": 42}),
        "log_health": lambda p: (True, {"status": "green"}),
        "log_stats": lambda p: (True, {"lines": 1000}),
        "llm_ping": lambda p: (True, {"status": "200"}),
        "log_search": lambda p: (True, {"entries": [
            {"ts": time.strftime("%Y-%m-%dT%H:%M:00Z", time.gmtime(time.time() - 600)),
             "level": "ERROR", "msg": "boom"},
            {"ts": "2026-11-01T09:00:00Z", "level": "ERROR", "msg": "old boom"}]}),
    }
    return ctx


# ---------------------------------------------------------------------------
# both dependencies available
# ---------------------------------------------------------------------------
def test_overview_full(dash, ctx):
    _tuples(ctx)
    ok_, card = dash.dash_overview({})
    assert ok_ is True
    assert card["partial"] is False and card["warnings"] == []
    assert card["network"] == {"net": "ok", "latency_ms": 42}
    assert card["logs"]["health"] == {"status": "green"}
    assert card["providers"][0]["status"] == "200"   # status is the HTTP code, as in the spec
    assert card["stamp"] == "tarelgo:diagnostics-dashboard:v1"
    assert any(a["event"] == "dash.overview" for a in ctx.audit_lines())
    assert "custom.tarelgo.dash.overview" in [n for n, _ in ctx.events]


def test_overview_is_cached(dash, ctx):
    _tuples(ctx)
    dash.dash_overview({})
    calls_before = len(ctx.calls)
    ok_, card = dash.dash_overview({})
    assert ok_ is True and card["generated_at"] is not None
    assert len(ctx.calls) == calls_before          # dependencies were not hit
    assert dash.TARELGO.stats["cache_hits"] == 1
    dash.TARELGO.cache["overview"]["ts"] -= 60     # ttl 30s passed
    dash.dash_overview({})
    assert len(ctx.calls) > calls_before           # cache expired -> real calls


def test_refresh_bypasses_cache(dash, ctx):
    _tuples(ctx)
    dash.dash_overview({})
    before = len(ctx.calls)
    dash.dash_overview({"refresh": True})
    assert len(ctx.calls) > before


# ---------------------------------------------------------------------------
# one dependency down -> partial + warnings
# ---------------------------------------------------------------------------
def test_overview_partial_without_logs(dash, ctx):
    _tuples(ctx)
    ctx.handlers.pop("log_health")     # tarelgo-logs disabled
    ctx.handlers.pop("log_stats")
    ok_, card = dash.dash_overview({})
    assert ok_ is True
    assert card["partial"] is True
    assert card["logs"] is None
    assert any("tarelgo-logs unavailable" in w for w in card["warnings"])
    assert card["network"] is not None          # what we have is still returned
    assert dash.TARELGO.deps["tarelgo-logs"] == "unavailable"


def test_overview_partial_without_net(dash, ctx):
    _tuples(ctx)
    ctx.handlers.pop("net_report")
    ok_, card = dash.dash_overview({})
    assert ok_ is True and card["partial"] is True
    assert any("net-doctor unavailable" in w for w in card["warnings"])
    assert card["logs"]["health"] is not None


def test_show_partial_false_refuses(dash, ctx):
    _tuples(ctx)
    ctx._cfg["dash_show_partial"] = "false"
    ctx.handlers.pop("net_report")
    ok_, payload = dash.dash_overview({})
    assert ok_ is False and "dependencies unavailable: net-doctor" in payload


# ---------------------------------------------------------------------------
# both dependencies down -> still a clean card
# ---------------------------------------------------------------------------
def test_overview_both_down(dash, ctx):
    _tuples(ctx)
    for k in ("net_report", "log_health", "log_stats", "llm_ping"):
        ctx.handlers.pop(k)
    ok_, card = dash.dash_overview({})
    assert ok_ is True and card["partial"] is True
    assert card["network"] is None and card["logs"] is None
    assert len(card["warnings"]) >= 2
    assert card["providers"][0]["status"] == "no-reply"


def test_health_down_when_all_deps_dead(dash, ctx):
    ctx.handlers = {}   # everything disabled
    dash._probe_deps()
    ok_, card = dash.dash_health({})
    assert ok_ is True and card["status"] == "down"
    assert "enable them" in card["note"]


def test_health_ok_degraded(dash, ctx):
    _tuples(ctx)
    dash._probe_deps()
    ok_, card = dash.dash_health({})
    assert card["status"] == "ok" and card["note"] is None
    ctx.handlers.pop("log_health")
    dash._probe_deps()
    ok_, card = dash.dash_health({})
    assert card["status"] == "degraded"


# ---------------------------------------------------------------------------
# the kernel without an action-call primitive
# ---------------------------------------------------------------------------
def test_no_primitive_kernel_still_responds(dash, ctx):
    class NoCallCtx:
        def log(self, *a):
            pass
        def config(self, key):
            return self._cfg.get(key)
        _cfg = {}
        def data_path(self, rel):
            return ctx.data_path(rel)
        def event_emit(self, *a):
            pass
    dash.TARELGO.bind(NoCallCtx())
    ok_, card = dash.dash_overview({})
    assert ok_ is True and card["partial"] is True
    assert any("action-call primitive" in w for w in card["warnings"])
    ok_, card = dash.dash_health({})
    assert card["status"] == "down"
    assert card["deps"]["net-doctor"] == "no-call-primitive"


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------
def test_providers_per_name(dash, ctx):
    _tuples(ctx)
    ok_, card = dash.dash_providers({})
    names = [p["name"] for p in card["providers"]]
    assert names == ["openrouter", "openai", "anthropic"]
    assert card["all_ok"] is True
    assert any(c["act"] == "llm_ping" for c in ctx.calls)


def test_providers_custom_list_and_failure(dash, ctx):
    _tuples(ctx)
    del ctx.handlers["llm_ping"]
    ok_, card = dash.dash_providers({"providers": "openrouter"})
    assert card["all_ok"] is False
    assert card["providers"][0]["status"] == "no-reply"
    assert "KeyError" in card["providers"][0]["error"]


# ---------------------------------------------------------------------------
# errors window
# ---------------------------------------------------------------------------
def test_errors_window_filters_old(dash, ctx):
    _tuples(ctx)
    ok_, card = dash.dash_errors({})
    assert ok_ is True and card["count"] == 1
    assert card["entries"][0]["msg"] == "boom"
    assert card["since"].endswith("Z")


def test_errors_dep_down_clean(dash, ctx):
    _tuples(ctx)
    ctx.handlers.pop("log_search")
    ok_, payload = dash.dash_errors({})
    assert ok_ is False and "tarelgo-logs unavailable" in payload


# ---------------------------------------------------------------------------
# slow calls and timeout budget
# ---------------------------------------------------------------------------
def test_slow_call_marked(dash, ctx):
    _tuples(ctx)
    dash.TARELGO.cache.clear()

    def slow(params):
        time.sleep(0.02)
        return (True, {"net": "ok"})
    ctx._cfg["dash_timeout_sec"] = "0"   # clamp -> lo bound 1s; simulate differently
    # instead of real sleeping, shrink the budget check by monkeypatching cfg_int
    orig = dash.TARELGO.cfg_int
    dash.TARELGO.cfg_int = lambda key, default, lo, hi: 0 if key == "dash_timeout_sec" else orig(key, default, lo, hi)
    ctx.handlers["net_report"] = slow
    ok_, card = dash.dash_overview({"refresh": True})
    dash.TARELGO.cfg_int = orig
    assert ok_ is True
    assert any("slow call" in w for w in card["warnings"])
    assert dash.TARELGO.slow_calls >= 1


# ---------------------------------------------------------------------------
# auto-enable dependencies (off by default)
# ---------------------------------------------------------------------------
def test_auto_enable_off_by_default(dash, ctx):
    dash._probe_deps()
    assert ctx.enabled == []


def test_auto_enable_on_calls_pride_control(dash, ctx):
    _tuples(ctx)
    ctx._cfg["dash_auto_enable_dependencies"] = "true"
    ctx.handlers.pop("log_health")     # tarelgo-logs looks disabled
    dash._probe_deps()
    assert ctx.enabled == ["tarelgo-logs"]
    assert any(a["event"] == "deps.auto_enabled" for a in ctx.audit_lines())


def test_auto_enable_refused_is_a_warning(dash, ctx):
    class RefusingCtx:
        _cfg = {"dash_auto_enable_dependencies": "true"}
        def log(self, *a):
            self.logs = getattr(self, "logs", [])
            self.logs.append(a)
        def config(self, key):
            return self._cfg.get(key)
        def plugin_enable(self, name):
            raise PermissionError("kernel said no")
        def data_path(self, rel):
            return ctx.data_path(rel)
        def event_emit(self, *a):
            pass
    dash.TARELGO.bind(RefusingCtx())
    dash._probe_deps()
    assert any(a["event"] == "deps.auto_refused" for a in ctx.audit_lines())
    assert dash.TARELGO.stats["auto_refused"] == 2  # both dependencies refused


# ---------------------------------------------------------------------------
# lifecycle / stamp
# ---------------------------------------------------------------------------
def test_on_load_reports_dep_map(dash, ctx):
    _tuples(ctx)
    dash.on_load(ctx)
    joined = " ".join(m for _, m in ctx.logs)
    assert "net-doctor available" in joined and "tarelgo-logs available" in joined


def test_every_call_is_audited(dash, ctx):
    _tuples(ctx)
    dash.dash_overview({})
    dash.dash_providers({})
    dash.dash_health({})
    events = {a["event"] for a in ctx.audit_lines()}
    assert {"dash.overview", "dash.providers", "dash.health"} <= events
    assert all(a.get("stamp") == "tarelgo:diagnostics-dashboard:v1"
               for a in ctx.audit_lines())
