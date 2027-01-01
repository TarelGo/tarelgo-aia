"""
STATUS: acceptance spec for the PLANNED NULL1 budget wave (null1-core 1.1:
null1_usage / null1_limit_set / null1_limit_get + resource-limiter
integration). The feature has NOT shipped yet, so this suite is NOT part
of CI — it runs locally only and becomes a CI gate the day the wave lands.
"""TarelGo AIA v1.3.3 — per-NULL1 budgets suite (null1-core 1.1 + resource-limiter 1.1).

Covers the TZ acceptance items for "Per-NULL1 hard-limиты":

  - aggregation per sigil from the bus: tokens (llm.call.finished),
    cost (provider_prices, USD per 1M tokens), tool_calls, hitl_calls
  - limits per NULL1: sigil override > class override > class default,
    0 = off; set/get/check actions
  - soft enforcement: custom.null1.limit_exceeded once per period, no deny
  - hard enforcement: the kernel kv snapshot `null1:budget` carries the
    deny list; resource-limiter's before_llm_call / before_tool_call
    BLOCK with denied_by_null1_budget (fail-closed, even in flag mode)
  - wait_approval stays reachable even under a hard deny
  - period rollover: the old deny clears and emits custom.null1.budget_reset
  - tool_calls_per_min via the usage_min table
  - report/top actions answer

Run:  python3 tests/test_null1_budget_v133.py     (expect ALL GREEN)
"""
import json
import os
import pathlib
import shutil
import sys

TMP = pathlib.Path("/tmp/aia-null1-budget-v133")
shutil.rmtree(TMP, ignore_errors=True)
TMP.mkdir(parents=True)

os.environ["AIA_DATA_DIR"] = str(TMP / "data")
os.environ["AIA_PLUGINS_DIR"] = str(pathlib.Path(__file__).resolve().parent.parent / "plugins")
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond), detail))
    print(f"  [{'ok ' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))


from aia import config, db  # noqa: E402
from aia.plugins import manager  # noqa: E402
from aia.plugins import events as events_mod  # noqa: E402
from aia.engine import actions as actions_mod  # noqa: E402

db.init()
SIGIL = "NULL1-AAAAA-BBBBB-CCCCC-DDDDD-EEEEE-P"
SIGIL2 = "NULL1-ZZZZZ-YYYYY-XXXXX-WWWWW-VVVVV-Q"
SNAP = TMP / "data" / "plugins" / "null1-core" / "budget_snapshot.json"


def jload(res):
    ok, detail = res
    if not ok:
        return {"_ok": False, "_err": str(detail)[:200]}
    try:
        return json.loads(detail)
    except ValueError:
        return {"_ok": True, "_unparsed": str(detail)[:200]}


def snap_state(sigil):
    try:
        snap = json.loads(SNAP.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return (snap.get("sigils") or {}).get(sigil) or {}

print("== load the pair ==")
manager.discover()
ok, msg = manager.enable("null1-core")
check("null1-core 1.1 loads", ok, msg[:140])
ok, msg = manager.enable("resource-limiter")
check("resource-limiter 1.1 loads", ok, msg[:140])

rl = manager._loaded["resource-limiter"].module
nk = manager._loaded["null1-core"].module

print("== identity learns agent -> sigil ==")
events_mod.emit("custom.temple.sigil", {"sigil": SIGIL, "agent_id": "a1", "class": "PRM"})
events_mod.emit("custom.temple.sigil", {"sigil": SIGIL2, "agent_id": "a2", "class": "PRM"})
check("sigil learned", nk._sigil_for_agent("a1") == SIGIL, nk._sigil_for_agent("a1"))

print("== aggregation: tokens + cost + tool + hitl ==")
db.kv_set("plugin_config:null1-core:provider_prices", json.dumps({"gemini": 1.0}))
events_mod.emit("llm.call.finished", {"provider": "gemini", "tokens": 5000,
                                      "agent_name": "a1"})
events_mod.emit("llm.call.finished", {"provider": "unknown-provider", "tokens": 2000,
                                      "agent_name": "a1"})
events_mod.emit("tool.call.started", {"action": "read_text", "agent_name": "a1"})
events_mod.emit("approval.requested", {"approval": 1, "agent_name": "a1"})
usage = json.loads(actions_mod.run_action("null1_usage", {"sigil": SIGIL, "period": "day"}, {})[1])
check("tokens aggregated (priced + free)", usage["tokens"] == 7000, str(usage)[:160])
check("cost = priced provider only (1 USD/1M x 5000 = 0.005)",
      abs(usage["cost_usd"] - 0.005) < 1e-9, str(usage["cost_usd"]))
check("llm/tool/hitl counters", usage["llm_calls"] == 2 and usage["tool_calls"] == 1
      and usage["hitl_calls"] == 1, str(usage)[:160])
check("unpriced provider costs honest zero",
      abs(usage["cost_usd"] - 0.005) < 1e-9)

print("== limits: override > class default, 0 = off ==")
ok, out = actions_mod.run_action("null1_limit_set",
                                 {"class": "CORE", "tokens_per_day": 100000}, {})
check("class default set", ok, str(out)[:140])
eff = json.loads(actions_mod.run_action("null1_limit_get", {"sigil": SIGIL}, {})[1])
check("class default effective", eff["limits"]["tokens_per_day"] == 100000, str(eff)[:160])
ok, out = actions_mod.run_action("null1_limit_set",
                                 {"sigil": SIGIL, "tokens_per_day": 10000}, {})
check("sigil override set", ok, str(out)[:140])
eff = json.loads(actions_mod.run_action("null1_limit_get", {"sigil": SIGIL}, {})[1])
check("override wins over class", eff["limits"]["tokens_per_day"] == 10000, str(eff)[:160])
eff2 = json.loads(actions_mod.run_action("null1_limit_get", {"sigil": SIGIL2}, {})[1])
check("other CORE sigil keeps class default",
      eff2["rclass"] == "CORE" and eff2["limits"]["tokens_per_day"] == 100000,
      str(eff2)[:200])

print("== soft: alert once per period, no deny ==")
soft_seen = []
events_mod.subscribe("test-watcher", "custom.null1.limit_exceeded",
                     lambda env: soft_seen.append(env["data"]))
events_mod.emit("llm.call.finished", {"provider": "gemini", "tokens": 6000,
                                      "agent_name": "a1"})   # 11000+2000... over 10000
state = snap_state(SIGIL)
check("soft mode does NOT deny", state.get("deny") == [], str(state)[:160])
check("soft alert fired once", len(soft_seen) == 1, str(soft_seen)[:200])
events_mod.emit("llm.call.finished", {"provider": "gemini", "tokens": 1000,
                                      "agent_name": "a1"})
check("soft alert NOT re-fired within the period", len(soft_seen) == 1,
      str(len(soft_seen)))

print("== hard: deny in snapshot, limiter blocks ==")
db.kv_set("plugin_config:null1-core:enforcement", "hard")
ok, out = actions_mod.run_action("null1_limit_set", {"sigil": SIGIL,
                                                     "tokens_per_day": 100}, {})
check("tight limit set", ok, str(out)[:100])
events_mod.emit("tool.call.started", {"action": "noop", "agent_name": "a1"})
state = snap_state(SIGIL)
check("hard budget DENY recorded", "tokens_per_day" in (state.get("deny") or []),
      str(state)[:200])
verdict = rl.before_llm_call({"prompt": "hi", "meta": {"agent_id": "a1",
                                                       "run_id": 1, "source": "task"}})
check("limiter blocks LLM call (denied_by_null1_budget)",
      verdict.get("verdict") == "block" and "denied_by_null1_budget" in verdict.get("reason", ""),
      str(verdict)[:200])
verdict = rl.before_tool_call({"action": "read_text",
                               "meta": {"agent_id": "a1", "run_id": 1, "source": "task"}})
check("limiter blocks tool call too", verdict.get("verdict") == "block"
      and "denied_by_null1_budget" in verdict.get("reason", ""), str(verdict)[:160])
check("block is fail-closed even in flag mode",
      rl._mode() == "flag" and verdict.get("verdict") == "block")
verdict = rl.before_tool_call({"action": "wait_approval",
                               "meta": {"agent_id": "a1", "run_id": 1}})
check("wait_approval stays reachable under a hard deny",
      verdict.get("verdict") == "allow", str(verdict)[:120])
block_events = []
events_mod.subscribe("test-watcher", "custom.limiter.exceeded",
                     lambda env: block_events.append(env["data"].get("limit")))
rl.before_llm_call({"prompt": "hi", "meta": {"agent_id": "a1", "run_id": 2}})
check("denial audited via custom.limiter.exceeded (null1_tokens_per_day)",
      "null1_tokens_per_day" in block_events, str(block_events))

print("== period rollover -> budget_reset ==")
reset_seen = []
events_mod.subscribe("test-watcher", "custom.null1.budget_reset",
                     lambda env: reset_seen.append(env["data"].get("sigil")))
snap = json.loads(SNAP.read_text(encoding="utf-8"))
snap["sigils"][SIGIL]["day"] = "2000-01-01"
SNAP.write_text(json.dumps(snap), encoding="utf-8")
actions_mod.run_action("null1_limit_set", {"sigil": SIGIL, "tokens_per_day": 999999}, {})
events_mod.emit("tool.call.started", {"action": "noop2", "agent_name": "a1"})
state = snap_state(SIGIL)
check("deny cleared once usage is under the lifted limit",
      state.get("deny") == [] and state.get("day") != "2000-01-01", str(state)[:120])
check("budget_reset emitted", SIGIL in reset_seen, str(reset_seen))

print("== tool_calls_per_min ==")
ok, out = actions_mod.run_action("null1_limit_set",
                                 {"sigil": SIGIL, "tool_calls_per_min": 3}, {})
for i in range(4):
    events_mod.emit("tool.call.started", {"action": "storm", "agent_name": "a1"})
verdict = rl.before_tool_call({"action": "read_text",
                               "meta": {"agent_id": "a1", "run_id": 3}})
check("tool storm denied by per-minute budget", verdict.get("verdict") == "block"
      and "tool_calls_per_min" in verdict.get("reason", ""), str(verdict)[:160])
state = snap_state(SIGIL)
check("deny list includes tool_calls_per_min",
      "tool_calls_per_min" in (state.get("deny") or []), str(state)[:200])

print("== check/report/top answer ==")
chk = jload(actions_mod.run_action("null1_limit_check", {"sigil": SIGIL}, {}))
check("limit_check verdict is BLOCKED (hard)", chk.get("verdict") == "BLOCKED (hard)",
      str(chk)[:200])
rep = jload(actions_mod.run_action("null1_report", {"period": "day"}, {}))
check("report tracks the entity", any(e["sigil"] == SIGIL for e in rep.get("entities", [])),
      str(rep)[:160])
check("report lists blocked_now (hard)", ok and rep.get("blocked_now"), str(rep)[:160])
top = jload(actions_mod.run_action("null1_top", {"metric": "tokens", "period": "day"}, {}))
check("top tokens lists the sigil", top.get("top")
      and top["top"][0]["sigil"] == SIGIL, str(top)[:160])
top = jload(actions_mod.run_action("null1_top", {"metric": "cost", "period": "day"}, {}))
check("top cost converts to USD", top.get("top")
      and abs(top["top"][0]["value"] - 0.012) < 0.000001, str(top)[:120])

print("== class:CORE override path ==")
ok, out = actions_mod.run_action("null1_limit_set",
                                 {"class": "CORE", "tool_calls_per_min": 999}, {})
eff2 = json.loads(actions_mod.run_action("null1_limit_get", {"sigil": SIGIL2}, {})[1])
check("class override reaches other sigil",
      eff2["limits"]["tool_calls_per_min"] == 999, str(eff2)[:160])

print("== unload/reload keeps budgets ==")
manager.disable("null1-core")
ok, msg = manager.enable("null1-core")
check("null1-core reloads (deck persists)", ok, msg[:140])
usage = json.loads(actions_mod.run_action("null1_usage", {"sigil": SIGIL, "period": "day"}, {})[1])
check("usage survived the reload", usage["tokens"] > 0, str(usage)[:120])

print()
green = sum(1 for _, okc, _ in CHECKS if okc)
print(f"{green}/{len(CHECKS)} checks green")
print("ALL GREEN" if green == len(CHECKS) else "FAILED")
sys.exit(0 if green == len(CHECKS) else 1)
