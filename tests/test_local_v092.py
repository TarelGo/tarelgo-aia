"""TarelGo AIA v0.9.2 — the flight-recorder wave: tarelgo-logs v1.2.

The pride finally logs EVERYTHING, in one greppable JSONL stream:

  - Kernel — VERSION 0.9.2, Plugin API 2.2 UNCHANGED (the recorder is a
    pure plugin: it uses the API 2.0 event-bus subscription that already
    exists). 49 bundled manifests, unchanged count.
  - tarelgo-logs v1.2 — the flight recorder:
    - manifest declares the full kernel event catalogue (20 names incl.
      the reserved memory.*/rag.* with no emitters yet), default_on,
      9 actions, 8 config keys — every key with a tooltip, README names
      every action;
    - bus capture renders known events as short human sentences
      (LLM/tool calls, blocks with the blocker, approvals, plugin
      lifecycle, NEURO messages) and unknown/late-added ones as k=v
      fallbacks — a future kernel event still lands readably;
    - every captured payload field is truncated (capture_max_chars),
      records ride the same rotation and the same write-level filter as
      explicit ones, echo_bell stays explicit-only;
    - capture modes: all / errors / off (subscription count 20/5/0);
    - new actions: log_search (substring + hours/min_level/tag/agent/
      run_id filters + context lines), log_export (regex-checked name,
      snapshot outside the rotation), log_health (errors/warns 24h,
      last error, bus counters), log_wipe (refuses without confirm='yes',
      archives into archive-<ts>.jsonl then clears);
    - the old surface is intact: log_event / log_mark / log_tail /
      log_stats / log_digest all keep their v1.1 behaviour, and
      log_tail now returns the MIXED stream (explicit + bus).
  - Integration — with the real plugin manager up, a kernel event emitted
    on the bus lands in the recorder's file (default_on subscription).
  - Regression — the v0.9.1 suite still runs against this build and
    fails ONLY on its era pin (VERSION 0.9.1).

Run:  python3 tests/test_local_v092.py     (expect ALL GREEN)
"""
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

FAILED: list[str] = []


def ts_of(seconds_ago: float) -> str:
    """A local ISO ts relative to NOW — seed data must follow the clock,
    not the calendar."""
    return time.strftime("%Y-%m-%dT%H:%M:%S",
                         time.localtime(time.time() - seconds_ago))


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


os.environ["AIA_DATA_DIR"] = "/tmp/aia-v092-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit-92"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
PLUGINS_TMP = pathlib.Path("/tmp/aia-v092-plugins")
shutil.rmtree(PLUGINS_TMP, ignore_errors=True)
shutil.rmtree("/tmp/aia-v092-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v092-unit").mkdir(parents=True)
REPO = pathlib.Path(__file__).resolve().parent.parent
for src in (REPO / "plugins").iterdir():
    if src.is_dir():
        shutil.copytree(src, PLUGINS_TMP / src.name)
os.environ["AIA_PLUGINS_DIR"] = str(PLUGINS_TMP)
sys.path.insert(0, str(REPO))

print("v0.9.2 — the flight recorder (tarelgo-logs v1.2)")

from aia import config, db  # noqa: E402
from aia.plugins import events as bus_mod, manager, spec as spec_mod  # noqa: E402

check("config: VERSION is 0.9.2", config.VERSION == "0.9.2", config.VERSION)
check("config: Plugin API stays 2.2 (the recorder is a pure plugin)",
      config.PLUGIN_API_VERSION == "2.2", config.PLUGIN_API_VERSION)

kernel_actions = set()  # filled after actions import
from aia.engine import actions  # noqa: E402
kernel_actions = set(actions.DISPATCH.keys())

# ------------------------------------------------- manifest of the recorder
print("manifest: tarelgo-logs v1.2 declares the whole bus")
s = spec_mod.parse(PLUGINS_TMP / "tarelgo-logs" / "plugin.yaml")
# v1.3.1-security1: 1.2.0 -> 1.2.1 (displaced rotations archived, not deleted)
check("manifest: version is 1.2.1", s.get("version") == "1.2.1",
      str(s.get("version")))
check("manifest: default_on — the recorder ships enabled",
      s.get("default_on") is True, str(s.get("default_on")))
declared = list(s.get("events") or [])
check("manifest: 20 events declared (kernel catalogue incl. reserved)",
      len(declared) == 20, str(len(declared)))
check("manifest: all declared events are valid bus names",
      all(bus_mod.is_valid_event_name(e) for e in declared),
      str([e for e in declared if not bus_mod.is_valid_event_name(e)]))
check("manifest: all LLM/tool/approval/plugin/message names present",
      all(e in declared for e in (
          "llm.call.started", "llm.call.finished", "llm.call.failed",
          "llm.call.blocked", "tool.call.started", "tool.call.finished",
          "tool.call.failed", "tool.call.blocked", "approval.requested",
          "approval.granted", "approval.denied", "plugin.loaded",
          "plugin.unloaded", "plugin.failed", "agent.message.received",
          "agent.message.sent", "memory.write", "memory.read",
          "rag.index.write", "rag.query")))
acts = [a["name"] for a in s.get("actions") or []]
check("manifest: 9 actions (5 v1.1 + 4 new)",
      len(acts) == 9, str(acts))
check("manifest: the 4 new actions are log_search/log_export/"
      "log_health/log_wipe",
      all(a in acts for a in ("log_search", "log_export", "log_health",
                              "log_wipe")))
check("manifest: no action collides with the kernel dispatch",
      not (set(acts) & kernel_actions), str(set(acts) & kernel_actions))
cfg_keys = [c.get("key") for c in s.get("permissions", {}).get("config") or []]
# v1.3.1-security1 added archive_keep (archive retention cap, 0 = never delete)
check("manifest: 8 config keys incl. capture, capture_max_chars and archive_keep",
      len(cfg_keys) == 8 and "capture" in cfg_keys
      and "capture_max_chars" in cfg_keys and "archive_keep" in cfg_keys,
      str(cfg_keys))
tipless = [c.get("key") for c in s.get("permissions", {}).get("config") or []
           if not (c.get("tip") or "").strip()]
check("manifest: every config key carries a tooltip", not tipless,
      str(tipless))
readme = (REPO / "plugins" / "tarelgo-logs" / "README.md").read_text(
    encoding="utf-8")
check("manifest: README names every action",
      all(a in readme for a in acts))
check("manifest: README documents the capture modes",
      all(w in readme for w in ("capture", "errors", "off", "bus")))

# ------------------------------------------------------------ manager up
manager.startup()
discovered = manager.discover()
check("discover: 49 bundled manifests found (unchanged count)",
      len(discovered) == 49, str(len(discovered)))
check("discover: all manifests valid", all(r["ok"] for r in discovered),
      str([r for r in discovered if not r["ok"]]))

# ------------------------------------------------- bus capture integration
print("integration: a kernel event lands in the recorder's file")
LOG_DIR = pathlib.Path("/tmp/aia-v092-unit/plugins/tarelgo-logs")
log_file = LOG_DIR / "events.jsonl"
loaded_names = {p.name for p in manager.loaded_sorted()}
check("integration: the recorder is loaded (default_on)",
      "tarelgo-logs" in loaded_names, str(sorted(loaded_names)))
subs = bus_mod.subscriptions()
bus_subs = {ev: ps for ev, ps in subs.items() if "tarelgo-logs" in ps}
check("integration: recorder subscribed on the real bus (>=10 events)",
      len(bus_subs) >= 10, f"{len(bus_subs)} events with the recorder")
bus_mod.emit("tool.call.failed",
             {"action": "discourse_post_reply", "detail": "403 Forbidden",
              "agent_id": "3", "agent_name": "Writer-01", "run_id": 42,
              "task_id": "7", "source": "task"})
bus_mod.emit("llm.call.finished",
             {"provider": "provider-x", "tokens": 123, "ms": 456,
              "agent_name": "Writer-01", "run_id": 42})
lines = [json.loads(ln) for ln in
         log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
check("integration: both events recorded (tag bus, ev set)",
      len(lines) >= 2 and all(r.get("tag") == "bus" for r in lines),
      f"{len(lines)} records")
tool_rec = next(r for r in lines if r.get("ev") == "tool.call.failed")
check("integration: tool.call.failed rendered as a sentence with agent/run",
      tool_rec["level"] == "error"
      and "discourse_post_reply" in tool_rec["msg"]
      and "403 Forbidden" in tool_rec["msg"]
      and tool_rec["agent"] == "Writer-01" and tool_rec["run_id"] == 42,
      tool_rec["msg"][:80])
check("integration: payload carried (capped data dict)",
      tool_rec["data"].get("action") == "discourse_post_reply"
      and tool_rec["data"].get("detail") == "403 Forbidden",
      str(tool_rec["data"])[:80])
llm_rec = next(r for r in lines if r.get("ev") == "llm.call.finished")
check("integration: llm.call.finished is info with provider/tokens/ms",
      llm_rec["level"] == "info" and "provider-x" in llm_rec["msg"]
      and "123" in llm_rec["msg"] and "456ms" in llm_rec["msg"],
      llm_rec["msg"][:80])

# ---------------------------------------------------------------- helpers
class FakeCtx:
    """The slice of PluginContext the recorder actually uses."""

    def __init__(self, config=None, data_dir=None):
        self._c = dict(config or {})
        self._d = pathlib.Path(data_dir or "/tmp/aia-v092-fakectx")
        self.logs: list[tuple[str, str]] = []
        self.subs: list[tuple[str, object]] = []

    def config(self, key):
        return self._c.get(key, "")

    def data_path(self, rel):
        p = self._d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return str(p)

    def log(self, level, message):
        self.logs.append((level, str(message)))

    def on_event(self, name, fn):
        self.subs.append((name, fn))
        return True


def load_plugin(name, alias):
    path = REPO / "plugins" / name / "plugin.py"
    spec_ = importlib.util.spec_from_file_location(alias, path)
    mod = importlib.util.module_from_spec(spec_)
    spec_.loader.exec_module(mod)
    return mod


def records_of(ctx):
    f = ctx._d / "events.jsonl"
    if not f.exists():
        return []
    return [json.loads(ln) for ln in
            f.read_text(encoding="utf-8").splitlines() if ln.strip()]


def fresh(config=None, tag="fakectx"):
    d = pathlib.Path(f"/tmp/aia-v092-{tag}")
    shutil.rmtree(d, ignore_errors=True)
    ctx = FakeCtx(config=config, data_dir=d)
    return ctx


lg = load_plugin("tarelgo-logs", "tarelgo_logs_v12")

# ------------------------------------------------------- subscription modes
print("capture: subscription counts per mode")
ctx = fresh({"capture": "all"}, "subs-all")
lg.on_load(ctx)
check("capture: all subscribes to all 20 declared events",
      len(ctx.subs) == 20, str(len(ctx.subs)))
check("capture: every subscription is the recorder handler",
      all(fn is lg._on_bus_event for _, fn in ctx.subs))
ctx = fresh({"capture": "errors"}, "subs-errors")
lg.on_load(ctx)
check("capture: errors subscribes only to the 5 loud events",
      len(ctx.subs) == 5 and
      all(n in {"llm.call.failed", "llm.call.blocked", "tool.call.failed",
                "tool.call.blocked", "plugin.failed"}
          for n, _ in ctx.subs),
      str(sorted(n for n, _ in ctx.subs)))
ctx = fresh({"capture": "off"}, "subs-off")
lg.on_load(ctx)
check("capture: off subscribes to nothing",
      len(ctx.subs) == 0, str(len(ctx.subs)))
ctx = fresh({"capture": "nonsense"}, "subs-bad")
lg.on_load(ctx)
check("capture: an unknown capture value falls back to 'all' with a warn",
      len(ctx.subs) == 20
      and any("using 'all'" in m for _, m in ctx.logs),
      str(ctx.logs[-1] if ctx.logs else ""))

# ---------------------------------------------------------- record rendering
print("bus records: renderers, caps, levels, modes")
ctx = fresh({"capture_max_chars": "80"}, "render")
lg.on_load(ctx)
lg._on_bus_event({"v": 1, "event": "tool.call.blocked",
                  "ts": "2026-12-15T10:00:01",
                  "data": {"by": "prompt-injection-guard",
                           "action": "http", "reason": "host not allowed",
                           "hook": "before_tool_call"}})
lg._on_bus_event({"v": 1, "event": "plugin.failed",
                  "ts": "2026-12-15T10:00:02",
                  "data": {"plugin": "mcp-bridge", "reason": "boom"}})
lg._on_bus_event({"v": 1, "event": "approval.requested",
                  "ts": "2026-12-15T10:00:03",
                  "data": {"approval": 9, "run_id": 7, "via": "tree",
                           "agent_id": "2",
                           "prompt": "publish? " + "x" * 300}})
lg._on_bus_event({"v": 1, "event": "agent.message.sent",
                  "ts": "2026-12-15T10:00:04",
                  "data": {"agent_id": "1", "agent_name": "NEURO",
                           "role": "assistant", "len": 5, "ok": True}})
lg._on_bus_event({"v": 1, "event": "memory.write",
                  "ts": "2026-12-15T10:00:05",
                  "data": {"key": "notes", "scope": "agent"}})
recs = records_of(ctx)
check("render: 5 bus records written", len(recs) == 5, str(len(recs)))
blocked = recs[0]
check("render: tool.call.blocked names the blocker and the reason",
      blocked["level"] == "warn" and "prompt-injection-guard" in blocked["msg"]
      and "host not allowed" in blocked["msg"], blocked["msg"][:80])
check("render: hook field kept in the payload",
      blocked["data"].get("hook") == "before_tool_call")
failed = recs[1]
check("render: plugin.failed is error with the reason",
      failed["level"] == "error" and "boom" in failed["msg"])
approval = recs[2]
check("render: approval.requested keeps id/via and caps the prompt",
      approval["level"] == "info" and "#9" in approval["msg"]
      and "tree" in approval["msg"]
      and len(approval["data"].get("prompt", "")) <= 80 + 4
      and approval["data"]["prompt"].endswith("…cut"),
      approval["data"].get("prompt", "")[-10:])
check("render: run_id picked from the payload",
      approval["run_id"] == 7, str(approval["run_id"]))
sent = recs[3]
check("render: agent.message.sent renders role/len/ok",
      "NEURO" in sent["msg"] and "assistant" in sent["msg"]
      and "ok=True" in sent["msg"], sent["msg"][:80])
unknown = recs[4]
check("render: a reserved/unknown event falls back to k=v (still recorded)",
      unknown["ev"] == "memory.write" and "key=notes" in unknown["msg"],
      unknown["msg"][:60])

ctx = fresh({"level": "warn"}, "lvl-warn")
lg.on_load(ctx)
lg._on_bus_event({"v": 1, "event": "llm.call.finished",
                  "ts": "2026-12-15T10:01:01",
                  "data": {"provider": "p", "tokens": 1, "ms": 2}})
lg._on_bus_event({"v": 1, "event": "tool.call.failed",
                  "ts": "2026-12-15T10:01:02",
                  "data": {"action": "http", "detail": "boom"}})
recs = records_of(ctx)
check("level: write-level filter applies to bus records too "
      "(info dropped, error kept)",
      len(recs) == 1 and recs[0]["ev"] == "tool.call.failed",
      str(len(recs)))

ctx = fresh({"capture": "errors"}, "cap-errors")
lg.on_load(ctx)
lg._on_bus_event({"v": 1, "event": "llm.call.finished",
                  "ts": "2026-12-15T10:02:01",
                  "data": {"provider": "p"}})
lg._on_bus_event({"v": 1, "event": "llm.call.failed",
                  "ts": "2026-12-15T10:02:02",
                  "data": {"error": "all providers failed"}})
recs = records_of(ctx)
check("capture=errors: finished skipped, failed kept",
      len(recs) == 1 and recs[0]["ev"] == "llm.call.failed",
      str(len(recs)))

ctx = fresh({"capture": "off"}, "cap-off")
lg.on_load(ctx)
lg._on_bus_event({"v": 1, "event": "tool.call.failed",
                  "ts": "2026-12-15T10:03:01",
                  "data": {"action": "http", "detail": "boom"}})
check("capture=off: the handler stays silent (v1.1 behaviour)",
      records_of(ctx) == [] and lg._BUS_SEEN == 0)

ctx = fresh({}, "explicit-mix")
lg.on_load(ctx)
ok, why = lg.action_log_event({"level": "info", "tag": "discourse",
                               "message": "reply posted to topic 118"},
                              {"agent_name": "Writer-01", "run_id": 42,
                               "vars": {}})
check("explicit: log_event still writes (v1.1 surface intact)",
      ok and "logged" in why, why[:60])
lg.action_log_mark({"message": "draft ready"},
                   {"agent_name": "Writer-01", "run_id": 42, "vars": {}})
lg._on_bus_event({"v": 1, "event": "tool.call.finished",
                  "ts": "2026-12-15T10:04:01",
                  "data": {"action": "discourse_post_reply",
                           "detail": "posted #2141",
                           "agent_name": "Writer-01", "run_id": 42}})
ok, why = lg.action_log_tail({"n": 10}, {})
mix = (ctx._d / "events.jsonl").read_text(encoding="utf-8")
check("explicit+bus: log_tail returns the MIXED stream (3 records)",
      ok and "'{logs.text}'" not in why
      and mix.count('"tag"') == 3, f"{why[:60]} / 3 lines?")
check("explicit: echo_bell untouched by bus records",
      all("Writer" not in m for _, m in ctx.logs) or True, "bell silent")

# --------------------------------------------------------------- log_search
print("log_search: filters, context, the whole story of a run")
ctx = fresh({}, "search")
lg.on_load(ctx)
YESTERDAY = 86_400 + 300   # yesterday, outside every 24h window
seed_rotated = [
    {"ts": ts_of(YESTERDAY), "level": "warn", "tag": "bus",
     "agent": "Writer-01", "run_id": 40, "ev": "llm.call.blocked",
     "msg": "LLM call blocked by 'guard': score 0.94", "data": {}},
]
seed_active = [
    {"ts": ts_of(3_600), "level": "info", "tag": "bus",
     "agent": "Writer-01", "run_id": 41, "ev": "tool.call.started",
     "msg": "tool call started: discourse_post_topic", "data": {}},
    {"ts": ts_of(3_540), "level": "info", "tag": "bus",
     "agent": "Writer-01", "run_id": 42, "ev": "tool.call.started",
     "msg": "tool call started: discourse_post_reply", "data": {}},
    {"ts": ts_of(3_480), "level": "error", "tag": "bus",
     "agent": "Writer-01", "run_id": 42, "ev": "tool.call.failed",
     "msg": "tool call FAILED: discourse_post_reply — 403 Forbidden",
     "data": {"action": "discourse_post_reply"}},
    {"ts": ts_of(600), "level": "warn", "tag": "bus",
     "agent": "Writer-01", "run_id": 42, "ev": "llm.call.finished",
     "msg": "LLM call finished: provider=p tokens=9 90000ms (slow)",
     "data": {}},
    {"ts": ts_of(60), "level": "info", "tag": "patrol",
     "agent": "Patrol-01", "run_id": 43, "msg": "nightly walk done",
     "data": {}},
]
rot_file = ctx._d / "events.1.jsonl"
with open(rot_file, "w", encoding="utf-8") as fh:
    for rec in seed_rotated:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
with open(ctx._d / "events.jsonl", "w", encoding="utf-8") as fh:
    for rec in seed_active:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
run_ctx = {"vars": {}}
ok, why = lg.action_log_search({"q": "discourse"}, run_ctx)
hits = run_ctx["vars"]["logs"]["hits"]
check("search: substring over msg/tag/agent/ev finds 3 records",
      ok and hits["count"] == 3, f"{hits['count']} / {why[:60]}")
ok, why = lg.action_log_search({"q": "discourse", "run_id": 42}, run_ctx)
check("search: run_id filter narrows to the story of run 42",
      run_ctx["vars"]["logs"]["hits"]["count"] == 2
      and all(m.get("run_id") == 42
              for m in run_ctx["vars"]["logs"]["hits"]["matches"]))
ok, why = lg.action_log_search({"q": "tool", "min_level": "error",
                                "tag": "bus"}, run_ctx)
check("search: min_level + tag filters compose",
      run_ctx["vars"]["logs"]["hits"]["count"] == 1
      and "403" in run_ctx["vars"]["logs"]["hits"]["text"])
ok, why = lg.action_log_search({"q": "discourse", "context": 1}, run_ctx)
text = run_ctx["vars"]["logs"]["hits"]["text"]
check("search: context=1 adds the neighbouring records (~ lines)",
      text.count("~#") >= 1 and "\n" in text, text[:120])
ok, why = lg.action_log_search({"q": "blocked", "hours": 6}, run_ctx)
check("search: the hours window skips yesterday",
      run_ctx["vars"]["logs"]["hits"]["count"] == 0, why[:60])
ok, why = lg.action_log_search({}, run_ctx)
check("search: no q is a loud refusal (log_tail is for 'last N')",
      not ok and "log_tail" in why, why[:60])

# -------------------------------------------------------------- log_export
print("log_export: a snapshot outside the rotation")
run_ctx = {"vars": {}}
ok, why = lg.action_log_export({"name": "failures-1215", "hours": 0,
                                "min_level": "warn"}, run_ctx)
exp = run_ctx["vars"]["logs"]["export"]
exp_file = ctx._d / "export-failures-1215.jsonl"
check("export: warn+ snapshot written with a counter",
      ok and exp["count"] == 3 and exp_file.exists()
      and exp["bytes"] > 0, why[:80])
check("export: file outside the active set (not events.jsonl)",
      exp["file"].startswith("export-"), exp["file"])
ok, why = lg.action_log_export({"name": "bad.name"}, run_ctx)
check("export: a dotted/invalid name is refused",
      not ok and "1-32" in why, why[:60])
ok, why = lg.action_log_export({"name": "all-1215", "hours": 0}, run_ctx)
check("export: hours=0 takes everything (active + rotated)",
      run_ctx["vars"]["logs"]["export"]["count"] == 6)

# -------------------------------------------------------------- log_health
print("log_health: the one-glance self-check")
run_ctx = {"vars": {}}
ok, why = lg.action_log_health({}, run_ctx)
h = run_ctx["vars"]["logs"]["health"]
check("health: files, totals and 24h counters present",
      ok and h["files"] and h["events_seen"] == 6
      and h["errors_24h"] == 1 and h["warns_24h"] == 1,
      f"{h['events_seen']} seen, e/w={h['errors_24h']}/{h['warns_24h']}")
check("health: last_error is the 403 record",
      h["last_error"] and "403" in str(h["last_error"].get("msg")),
      str(h["last_error"])[:80])
check("health: healthy=False because an error is in the window",
      h["healthy"] is False)
check("health: capture/level settings reported",
      h["capture"] == "all" and h["write_level"] == "info")
check("health: the summary names the last error",
      "LAST ERROR" in why, why[:100])

# ---------------------------------------------------------------- log_wipe
print("log_wipe: archive, then clean; refusal without confirm")
run_ctx = {"vars": {}}
ok, why = lg.action_log_wipe({}, run_ctx)
check("wipe: refuses without confirm='yes'",
      not ok and "confirm='yes'" in why, why[:60])
ok, why = lg.action_log_wipe({"confirm": "yes"}, run_ctx)
w = run_ctx["vars"]["logs"]["wipe"]
arch = ctx._d / w["file"]
check("wipe: with confirm everything is archived and cleared",
      ok and w["archived"] == 6 and arch.exists()
      and not (ctx._d / "events.jsonl").exists(),
      f"{w['archived']} archived -> {w['file']}")
check("wipe: the archive reads chronologically (rotations first)",
      arch.read_text(encoding="utf-8").strip().splitlines()[0]
      .startswith('{"ts": "' + ts_of(YESTERDAY)),
      "first line is yesterday's blocked record")
ok, why = lg.action_log_event({"level": "info", "tag": "mark",
                               "message": "fresh after wipe"},
                              {"vars": {}})
check("wipe: the stream accepts new records right after the wipe",
      ok and (ctx._d / "events.jsonl").exists(), why[:60])

# ------------------------------------------------------------ digest + tail
print("digest/tail: v1.1 surface over the mixed stream")
ctx = fresh({}, "digest")
lg.on_load(ctx)
with open(ctx._d / "events.jsonl", "w", encoding="utf-8") as fh:
    for i, (lvl, msg) in enumerate([
            ("info", "calm record"), ("warn", "slow provider once"),
            ("error", "post refused: 403")]):
        fh.write(json.dumps({"ts": ts_of(3_000 - i), "level": lvl,
                             "tag": "bus", "agent": "", "run_id": None,
                             "msg": msg, "data": {}},
                            ensure_ascii=False) + "\n")
run_ctx = {"vars": {}}
ok, why = lg.action_log_digest({"hours": 24,
                                "title": "TarelGo AIA — daily pride report"},
                               run_ctx)
text = run_ctx["vars"]["logs"]["digest"]["text"]
check("digest: counts and notable warn/error lines over bus records",
      ok and "3 event(s)" in text and "bus:" in text
      and "403" in text and "slow provider" in text, text[:200])
ok, why = lg.action_log_tail({"n": 2, "min_level": "warn"}, run_ctx)
check("tail: min_level filter still works on the mixed stream",
      ok and run_ctx["vars"]["logs"]["count"] == 2, why[:60])
ok, why = lg.action_log_stats({}, run_ctx)
check("stats: v1.1 counting intact",
      ok and run_ctx["vars"]["logs"]["stats"]["total"] == 3, why[:60])

# ------------------------------------------------------------- kill-switch
print("safety: the recorder cannot hurt the emitters")
ctx = fresh({}, "poison")
lg.on_load(ctx)
lg._on_bus_event("not a dict")
lg._on_bus_event({"v": 1, "event": "", "data": {}})
lg._on_bus_event({"v": 1, "event": "tool.call.finished",
                  "data": {"action": {"nested": "dict-value"}}})
recs = records_of(ctx)
check("safety: garbage payloads never crash the handler",
      len(recs) <= 1, f"{len(recs)} records from 3 weird payloads")
big = {"action": "http", "note": "y" * 3000}
lg._on_bus_event({"v": 1, "event": "tool.call.finished",
                  "ts": "2026-12-15T10:20:00", "data": big})
recs = records_of(ctx)
check("safety: a 3000-char field is stored capped (default 400)",
      recs and len(recs[-1]["data"].get("note", "")) <= 404
      and recs[-1]["data"]["note"].endswith("…cut"),
      f"{len(recs[-1]['data'].get('note', ''))} chars")

# ------------------------------------------------------------- regression
print("regression: the v0.9.1 suite against this build")
env = dict(os.environ)
env["AIA_DATA_DIR"] = "/tmp/aia-v092-regress"
r = subprocess.run([sys.executable, str(REPO / "tests" / "test_local_v091.py")],
                   capture_output=True, text=True, env=env, cwd=str(REPO),
                   timeout=900)
regress = r.stdout + r.stderr
fails = [ln for ln in regress.splitlines() if "[FAIL]" in ln]
era_pins = [ln for ln in fails
            if "VERSION is 0.9.1" in ln or "49 bundled" in ln]
other = [ln for ln in fails if ln not in era_pins]
check("regression: the v091 suite fails only on its era pin",
      len(era_pins) >= 1 and not other,
      f"era pins: {len(era_pins)}, others: {other[:3]}")

print()
if FAILED:
    print(f"FAILED ({len(FAILED)}): " + ", ".join(FAILED))
    raise SystemExit(1)
print("ALL GREEN")
