"""Standalone contract tests — diagnostics-station v2.0.0 (the Manager).

The pack-wide minimum battery:
  - manifest: semver version, api >=2.1, author/license fields,
    declared entry exists;
  - the entry imports cleanly and on_load() accepts a jailed fake ctx;
  - every declared action answers in the kernel contract shape
    ((ok, detail), ok: bool, detail: str) even when called with EMPTY
    params — refusals are data, never crashes;
  - the empty-param refusal is idempotent (same shape on the repeat);
  - on_unload() (when present) runs without a crash;
  - the Manager (v2): hooks declared, priority 150, the decision engine
    (order / rules / pin / NULL1 bindings), the hook roundtrip, the NULL1
    prompt modes, usage recording, A/B against a fake transport, the deck
    files present.

Run:  python3 tests/test_diagnostics_station.py     (expect ALL GREEN)
"""
import pathlib
import sys
import tempfile
import types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import (FakeCtx, check, finish, load_module,  # noqa: E402
                      manifest)

state: list = []
DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-diagnostics_station-test-"))


def check_(name, cond, detail=""):
    return check(name, cond, detail, state=state)


def _stub_aia_kernel_modules():
    """Stand-ins for the kernel modules some plugins import (aia.crypto,
    aia.config, aia.db, aia.plugins.hooks) — same shapes as the kernel,
    jailed to a temp dir, no network."""
    aia = types.ModuleType("aia")
    crypto = types.ModuleType("aia.crypto")
    crypto.encrypt = lambda text: text
    crypto.decrypt = lambda token: token or ""
    aia.crypto = crypto

    config = types.ModuleType("aia.config")
    config.VERSION = "test"
    config.DATA_DIR = DATA          # jailed to the temp root
    config.PLUGINS_DIR = HERE.parent / "plugins"
    aia.config = config

    db = types.ModuleType("aia.db")
    db.kv_get = lambda key: None
    db.kv_set = lambda key, value: None
    aia.db = db

    plugins_pkg = types.ModuleType("aia.plugins")
    hooks = types.ModuleType("aia.plugins.hooks")

    def allow():
        return {"verdict": "allow"}

    def modify(payload=None):
        return {"verdict": "modify", "payload": payload or {}}

    def block(reason=""):
        return {"verdict": "block", "reason": str(reason or "")[:300]}

    def halt(reason=""):
        return {"verdict": "halt", "reason": str(reason or "")[:300]}

    hooks.allow, hooks.modify, hooks.block, hooks.halt = \
        allow, modify, block, halt
    hooks.ALLOW, hooks.MODIFY, hooks.BLOCK, hooks.HALT = \
        "allow", "modify", "block", "halt"
    plugins_pkg.hooks = hooks
    aia.plugins = plugins_pkg

    sys.modules.setdefault("aia", aia)
    sys.modules.setdefault("aia.crypto", crypto)
    sys.modules.setdefault("aia.config", config)
    sys.modules.setdefault("aia.db", db)
    sys.modules.setdefault("aia.plugins", plugins_pkg)
    sys.modules.setdefault("aia.plugins.hooks", hooks)


_stub_aia_kernel_modules()

PID = "diagnostics-station"
MOD = load_module(PID, "diagnostics_station_test_mod")
SPEC = manifest(PID)
CTX = FakeCtx(PID, DATA / PID)


# -- 1. manifest contract -----------------------------------------------
import re  # noqa: E402

check_("manifest: semver version", bool(re.match(r"^\d+\.\d+\.\d+$",
       str(SPEC.get("version", "")))))
api = str(SPEC.get("api", ""))
m = re.match(r"^>=\s*(\d+)\.(\d+)", api)
check_("manifest: api >=2.1", bool(m) and
       (int(m.group(1)), int(m.group(2))) >= (2, 1), api)
UNKNOWN_KEYS = {"name", "version", "api", "description", "entry",
                "permissions", "actions", "priority", "hooks", "events",
                "on_failure", "default_on", "provides_ui_config",
                "sandbox"}
uk = set(SPEC) - UNKNOWN_KEYS
check_("manifest: kernel schema (no unknown keys)", not uk, str(sorted(uk)))
rd = (pathlib.Path(HERE.parent / "plugins" / PID / "README.md"))
rd_head = rd.read_text(encoding="utf-8")[:400] if rd.exists() else ""
check_("author/license declared (README metadata line)",
       "**License:** MIT" in rd_head and "**Author:** TarelGo" in rd_head)
check_("manifest: entry exists",
       (pathlib.Path(HERE.parent / "plugins" / PID /
        str(SPEC.get("entry") or "plugin.py"))).exists())

# -- 2. on_load under a jailed fake ctx ---------------------------------
onload = getattr(MOD, "on_load", None)
if callable(onload):
    try:
        onload(CTX)
        check_("on_load accepts a jailed fake ctx", True)
    except Exception as e:  # a load crash is a bug, not a refusal
        check_("on_load accepts a jailed fake ctx", False,
               f"{type(e).__name__}: {e}")
else:
    check_("on_load (module keeps its own state)", True)

# -- 3+4. every declared action: contract shape + idempotent refusal ----
ACTIONS = SPEC.get("actions") or []
check_("manifest declares actions or kernel hooks",
       len(ACTIONS) >= 1 or callable(onload))

for act in ACTIONS:
    aname = str(act.get("name") or "")
    fname = str(act.get("function") or f"action_{aname}")
    fn = getattr(MOD, fname, None)
    check_(f"action {aname}: function {fname}() exists", callable(fn))
    if not callable(fn):
        continue
    r1 = r2 = None
    err1 = err2 = ""
    try:
        r1 = fn({}, {})
    except Exception as e:
        err1 = f"{type(e).__name__}: {e}"
    try:
        r2 = fn({}, {})
    except Exception as e:
        err2 = f"{type(e).__name__}: {e}"
    check_(f"action {aname}: empty params -> (ok, detail), not a crash",
           isinstance(r1, tuple) and len(r1) == 2
           and isinstance(r1[0], bool) and isinstance(r1[1], str),
           err1 or f"shape={type(r1).__name__}")
    check_(f"action {aname}: the refusal is idempotent",
           isinstance(r2, tuple) and len(r2) == 2
           and isinstance(r2[0], bool) and isinstance(r2[1], str),
           err2 or f"shape={type(r2).__name__}")

# -- 5. on_unload --------------------------------------------------------
onunload = getattr(MOD, "on_unload", None)
if callable(onunload):
    try:
        onunload(CTX)
        check_("on_unload runs cleanly", True)
    except Exception as e:
        check_("on_unload runs cleanly", False, f"{type(e).__name__}: {e}")
else:
    check_("on_unload (not declared)", True)

# -- 6. the Neural Network Manager (v2) ----------------------------------
core = MOD._core()
check_("manager: all three hooks declared",
       set(SPEC.get("hooks") or []) ==
       {"before_llm_call", "provider_select", "after_llm_call"},
       str(SPEC.get("hooks")))
check_("manager: priority 150 (the last routing word)",
       int(SPEC.get("priority", 500)) == 150, str(SPEC.get("priority")))
check_("manager: default_on true (ships enabled)",
       SPEC.get("default_on") is True, str(SPEC.get("default_on")))
check_("manager: identity event declared",
       "custom.temple.sigil" in (SPEC.get("events") or []))
check_("manager: on_load subscribed to custom.temple.sigil",
       "custom.temple.sigil" in CTX.subscribed, str(CTX.subscribed))

DB = MOD._DB(CTX)
ok, _ = MOD.action_station_add(
    {"id": "srv-a", "label": "Provider A",
     "base_url": "https://api.example.com/v1", "model": "big-model",
     "kind": "openai", "category": "paid", "api_key_ref": "secret:custom_1"}, {})
check_("manager: station_add works", ok)
MOD.action_station_model_set({"server_id": "srv-a", "model": "big-model",
                              "context_k": 128, "cost_in_per_m": 0.5,
                              "cost_out_per_m": 1.5}, {})
MOD.action_station_route_set({"id": "r-big", "server_id": "srv-a",
                              "model": "big-model", "pos": 10}, {})
MOD.action_station_route_set({"id": "r-fast", "server_id": "srv-a",
                              "model": "fast-model", "pos": 20}, {})

d = core.decide(CTX, DB, {"source": "chat"}, "hello there friend")
check_("manager: order fallback picks pos 10",
       bool(d) and d["route_id"] == "r-big" and d["why"] == "order", str(d))
sp = core.build_spec(CTX, DB, d)
check_("manager: spec carries kind/base/model",
       bool(sp) and sp["provider"]["kind"] == "openai"
       and sp["provider"]["base_url"] == "https://api.example.com/v1"
       and sp["provider"]["model"] == "big-model", str(sp)[:160])
check_("manager: failover fallbacks bounded 0..3",
       bool(sp) and 0 <= len(sp["fallbacks"]) <= 3, str(len((sp or {}).get("fallbacks", []))))
check_("manager: classifier sees code",
       "code" in core.classify("please fix def broken(): pass"))
check_("manager: classifier sees ru",
       "ru" in core.classify("Привет, как дела? Ответь вопросом?"))

CTX.configs["auto_rules_json"] = '[{"match": "code", "route": "r-big"}, {"match": "*", "route": "r-fast"}]'
d = core.decide(CTX, DB, {"source": "chat"}, "fix def broken(): pass")
check_("manager: rule routes code -> r-big",
       bool(d) and d["route_id"] == "r-big" and d["why"] == "rule:code", str(d))
CTX.configs["override_mode"] = "auto"
DB.kv_set("pinned_route", "r-fast")
d = core.decide(CTX, DB, {"source": "chat"}, "fix def broken(): pass")
check_("manager: pinned beats rules in auto",
       bool(d) and d["route_id"] == "r-fast" and d["why"] == "pinned", str(d))

core.learn_identity(DB, {"agent_id": "7", "sigil": "N-0001-PRM", "class": "PRM"})
MOD.action_station_bind_set({"scope_type": "sigil", "scope_value": "N-0001-PRM",
                             "route_id": "r-big"}, {})
DB.kv_set("pinned_route", "")
CTX.configs["override_mode"] = "always"
d = core.decide(CTX, DB, {"agent_id": "7", "source": "task"}, "hello")
check_("manager: sigil binding wins (souls distribution)",
       bool(d) and d["route_id"] == "r-big" and d["why"].startswith("bound:")
       and d["sigil"] == "N-0001-PRM", str(d))

out = MOD.hook_before_llm_call({"prompt": "hello", "system": "persona",
                                "meta": {"agent_id": "7", "source": "task"}})
check_("manager: before hook allows in manual prompt mode",
       out is None or out.get("verdict") == "allow", str(out)[:120])
out = MOD.hook_provider_select({"meta": {"agent_id": "7", "source": "task"}})
prov = (out or {}).get("payload", {}).get("provider", {})
check_("manager: provider_select pins the bound spec",
       (out or {}).get("verdict") == "modify" and prov.get("model") == "big-model",
       str(out)[:160])
check_("manager: the secret ref never leaks as text",
       "secret:" not in str(prov.get("key", "")))
MOD.hook_after_llm_call({"text": "a fine answer", "prompt": "hello",
                         "meta": {"agent_id": "7", "source": "task"}})
u = core.usage_of(DB, "r-big", core.buckets()[0])
check_("manager: after hook records usage",
       u["calls"] == 1 and u["ok"] == 1 and u["tokens"] > 0, str(dict(u)))

MOD.action_station_prompt_set({"id": "p-analyst", "title": "Analyst",
                               "body": "You are a strict analyst.",
                               "bind_class": "PRM"}, {})
CTX.configs["null1_prompt_mode"] = "auto"
out = MOD.hook_before_llm_call({"prompt": "hello", "system": "persona",
                                "meta": {"agent_id": "7", "source": "task"}})
sys2 = (out or {}).get("payload", {}).get("system", "")
check_("manager: NULL1 auto prompt prepends to the persona",
       sys2.startswith("You are a strict analyst.") and "persona" in sys2,
       sys2[:80])
CTX.configs["null1_prompt_mode"] = "off"
out = MOD.hook_before_llm_call({"prompt": "hello", "system": "persona",
                                "meta": {"agent_id": "7", "source": "task"}})
check_("manager: NULL1 prompt mode off never touches the system",
       out is None or (out.get("payload") or {}).get("system") == "persona",
       str(out)[:120])
CTX.configs["null1_prompt_mode"] = "manual"

CTX.http_responses = [
    {"ok": True, "status": 200, "error": "",
     "text": '{"choices":[{"message":{"content":"A says hi"}}]}'},
    {"ok": True, "status": 200, "error": "",
     "text": '{"choices":[{"message":{"content":"B says hi"}}]}'},
]
ok, detail = MOD.action_station_ab_test({"prompt": "hi", "a": "r-big",
                                         "b": "srv-a|fast-model"}, {})
check_("manager: A/B works against the fake transport",
       ok and "A/B done" in detail, str(detail))
check_("manager: A/B recorded two answers",
       len(CTX.http_calls) >= 2 and "api.example.com" in CTX.http_calls[-2]["url"])

ok, detail = MOD.action_station_routes_list({"sort": "cost"}, {})
check_("manager: routes_list sorts by cost", ok and "sort=cost" in detail, detail)
ok, detail = MOD.action_station_usage_report({"span": "day"}, {})
check_("manager: usage report aggregates", ok and "routed call" in detail, detail)
ok, detail = MOD.action_station_soul_next({}, {})
check_("manager: soul_next points at temple",
       ok and "temple_sigil_issue" in detail, detail)
ok, detail = MOD.action_station_deck_info({}, {})
check_("manager: deck_info returns the command", ok and "station_deck.py" in detail, detail)

import py_compile as _py_compile  # noqa: E402
_PLUGIN_DIR = pathlib.Path(HERE.parent / "plugins" / PID)
try:
    _py_compile.compile(str(_PLUGIN_DIR / "station_deck.py"), doraise=True)
    check_("deck: sidecar compiles", True)
except Exception as e:  # noqa: BLE001
    check_("deck: sidecar compiles", False, str(e))
check_("deck: ui/deck.html exists", (_PLUGIN_DIR / "ui" / "deck.html").is_file())

finish(state, PID + " contract battery")
