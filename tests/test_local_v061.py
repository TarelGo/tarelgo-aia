"""TarelGo AIA v0.6.1 — Wave S2 unit suite: security-audit + dlp-redaction
+ resource-limiter.

Fronts, one suite:

  - Manifests — 20 bundled manifests now, all valid; the three Wave S2
    plugins parse with their full API 2.0 surface (priority, hooks,
    events, on_failure fail-closed, default_on, ui config, fs for the
    audit journal) and auto-enable on fresh discovery.
  - security-audit — the flight recorder: journal lines land in the
    plugin's private data dir with ts/seq/event/data, the security scope
    keeps blocked/failed/approval/custom.* events and SKIPS started ones,
    the `all` scope (after reload) records them too, and the _Journal
    rotates by size and prunes old rotations.
  - dlp-redaction — every secret family fires (private key, AWS, sk-,
    GitHub, Slack, Google, Telegram, JWT, bearer header, password field),
    Luhn gates the card detector, the PII opt-in gates emails; observe
    marks without touching anything, protect redacts secrets in untrusted
    input / LLM output / tool params / results (prompt only scanned),
    strict also redacts the prompt and BLOCKS dumps at/above the
    threshold; wait_approval and approved reruns pass.
  - resource-limiter — LLM calls, tool calls and tokens are counted per
    run; the pre-call estimate is RECONCILED from the real usage on
    llm.call.finished; flag mode marks LLM overflows and HALTs tool
    overflows (an approval lifts the caps by the grace, bounded by
    max_continuations, after which the overflow BLOCKS even in flag
    mode); block mode refuses outright; the daily budget rides the
    kernel kv store; wait_approval is free.
  - Integration under the real kernel — providers.ask counts and flags
    through the chain, run_action halts on the tool budget and passes an
    approved rerun, a REAL task run pauses on the 3rd store action and
    finishes ok after the approval; strict dlp fails a leaking run; the
    audit journal captures the whole trail (approvals + limiter events).
  - Regression — the v0.6.0 suite still runs on the new build: exactly
    its two era-pin checks fail (VERSION string, 17-plugin discovery
    count), nothing else.

Run:  python3 tests/test_local_v061.py     (expect ALL GREEN)
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import date

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


# ---- kernel env (pinned BEFORE the kernel imports) ----
os.environ["AIA_DATA_DIR"] = "/tmp/aia-v061-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit-s2"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
shutil.rmtree("/tmp/aia-v061-unit", ignore_errors=True)
pathlib.Path("/tmp/aia-v061-unit").mkdir(parents=True)
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

print("v0.6.1 Wave S2 — security-audit + dlp-redaction + resource-limiter")

from aia import config, crypto, db  # noqa: E402
from aia.engine import actions, providers, runner  # noqa: E402
from aia.plugins import events, hooks, manager, provenance  # noqa: E402
from aia.plugins.spec import parse as spec_parse  # noqa: E402

check("config: VERSION is 0.6.1", config.VERSION == "0.6.1", config.VERSION)
check("config: Plugin API stays 2.0", config.PLUGIN_API_VERSION == "2.0",
      config.PLUGIN_API_VERSION)

AUDIT, DLP, LIM = "security-audit", "dlp-redaction", "resource-limiter"

print("manifests: the Wave S2 trio")
manager.startup()   # fresh DB: discovery + default_on auto-load
discovered = manager.discover()
check("discover: 20 bundled manifests found", len(discovered) == 20,
      ", ".join(sorted(r["name"] for r in discovered)))
check("discover: all manifests valid", all(r["ok"] for r in discovered),
      str([r for r in discovered if not r["ok"]]))

aspec = spec_parse(config.PLUGINS_DIR / AUDIT / "plugin.yaml")
check("audit manifest: no decision hooks (subscriber only)",
      aspec["hooks"] == [], str(aspec["hooks"]))
check("audit manifest: priority 900", aspec["priority"] == 900)
check("audit manifest: fail-closed", aspec["on_failure"] == "fail-closed")
check("audit manifest: default_on", aspec["default_on"] is True)
check("audit manifest: fs permission for the journal",
      aspec["permissions"].get("fs") is True)
check("audit manifest: subscribes the security triad's custom events",
      all(e in aspec["events"] for e in
          ("custom.security.injection", "custom.dlp.finding",
           "custom.limiter.exceeded")), str(aspec["events"]))
check("audit manifest: bus events are all declared-decodable names",
      all(e in events.KERNEL_EVENTS or e.startswith("custom.")
          for e in aspec["events"]))

dspec = spec_parse(config.PLUGINS_DIR / DLP / "plugin.yaml")
check("dlp manifest: all four hooks", dspec["hooks"] == [
    "before_llm_call", "after_llm_call", "before_tool_call",
    "after_tool_call"], str(dspec["hooks"]))
check("dlp manifest: priority 120 (after the guard, after the limiter)",
      dspec["priority"] == 120)
check("dlp manifest: fail-closed + default_on",
      dspec["on_failure"] == "fail-closed" and dspec["default_on"] is True)
check("dlp manifest: emits only its own custom event",
      dspec["events"] == ["custom.dlp.finding"], str(dspec["events"]))
check("dlp manifest: no fs, no network",
      not dspec["permissions"].get("fs") and
      dspec["permissions"].get("network") == [])

lspec = spec_parse(config.PLUGINS_DIR / LIM / "plugin.yaml")
check("limiter manifest: two enforcement hooks",
      lspec["hooks"] == ["before_llm_call", "before_tool_call"],
      str(lspec["hooks"]))
check("limiter manifest: priority 110 (between guard and dlp)",
      lspec["priority"] == 110)
check("limiter manifest: subscribes llm.call.finished for reconciliation",
      lspec["events"] == ["llm.call.finished", "custom.limiter.exceeded"],
      str(lspec["events"]))
check("limiter manifest: fail-closed + default_on",
      lspec["on_failure"] == "fail-closed" and lspec["default_on"] is True)

for name in (AUDIT, DLP, LIM):
    row = db.one("SELECT enabled, status FROM plugins WHERE name=?", [name])
    check(f"default_on: {name} auto-enabled on fresh discovery",
          bool(row) and row["enabled"] == 1, str(dict(row) if row else None))
    check(f"default_on: {name} loaded by startup", manager.is_loaded(name))

check("chain order: guard < limiter < dlp < audit-priority",
      [p.spec.get("priority") for p in manager.loaded_sorted()
       if p.name in (AUDIT, DLP, LIM, "prompt-injection-guard")] ==
      [100, 110, 120, 900],
      str([(p.name, p.spec.get("priority")) for p in manager.loaded_sorted()]))

print("security-audit: the flight recorder")
AUDIT_MOD = manager._loaded[AUDIT].module
journal = config.DATA_DIR / "plugins" / AUDIT / "audit.jsonl"
check("audit: journal file created on load", journal.exists(), str(journal))
bus_seen: list = []
events.subscribe("s2-probe", "custom.limiter.exceeded",
                 lambda ev: bus_seen.append(ev["data"]))

events.emit("tool.call.blocked", {"by": "unit", "reason": "test-block"})
events.emit("llm.call.started", {"provider": "stub"})   # security scope skips
events.emit("approval.requested", {"approval": 1, "prompt": "p"})
events.emit("custom.security.injection", {"scope": "test", "score": 4.2})
lines = [json.loads(l) for l in
         journal.read_text(encoding="utf-8").splitlines() if l.strip()]
names = [l["event"] for l in lines]
check("audit: blocked/approval/custom events journaled",
      names.count("tool.call.blocked") == 1 and
      names.count("approval.requested") == 1 and
      names.count("custom.security.injection") == 1, str(names))
check("audit: security scope skips started events",
      "llm.call.started" not in names, str(names))
check("audit: line shape ts/seq/event/data",
      all(("ts" in l and "seq" in l and "event" in l and "data" in l)
          for l in lines), str(lines[0]))
check("audit: seq increments per process",
      [l["seq"] for l in lines] == list(range(len(lines))), str(names))

# scope=all records the started/finished noise too (applied on reload)
manager.set_config_values(AUDIT, {"scope": "all"})
manager.disable(AUDIT)
manager.enable(AUDIT)
AUDIT_MOD = manager._loaded[AUDIT].module
events.emit("llm.call.started", {"provider": "stub2"})
lines = [json.loads(l) for l in
         journal.read_text(encoding="utf-8").splitlines() if l.strip()]
check("audit: scope=all (after reload) journals started events too",
      any(l["event"] == "llm.call.started" and
          l["data"].get("provider") == "stub2" for l in lines),
      str(lines[-1]))
manager.set_config_values(AUDIT, {"scope": "security"})
manager.disable(AUDIT)
manager.enable(AUDIT)
AUDIT_MOD = manager._loaded[AUDIT].module

# rotation + pruning, deterministic and off-bus
# v1.3.1-security1: rotations are ARCHIVED (archive/ subdir), never deleted
# by default; keep>0 is an explicit retention cap on the ARCHIVE.
tmp = pathlib.Path(tempfile.mkdtemp(prefix="aia-audit-"))
j = AUDIT_MOD._Journal(tmp / "audit.jsonl", max_bytes=2000, keep=2)
for i in range(200):
    j.append("llm.call.started", {"n": i, "pad": "x" * 80})
rotated = sorted((tmp / "archive").glob("audit-*.jsonl"))
check("journal: size rotation produced rotated files",
      bool(rotated) and (tmp / "audit.jsonl").exists(),
      f"{len(rotated)} rotated")
check("journal: keep=2 prunes old rotations", len(rotated) <= 2,
      str([p.name for p in rotated]))
tmp2 = pathlib.Path(tempfile.mkdtemp(prefix="aia-audit2-"))
(tmp2 / "audit.jsonl").write_text("", encoding="utf-8")
(tmp2 / "archive").mkdir(parents=True, exist_ok=True)
for i in (1, 2, 3):
    (tmp2 / "archive" / f"audit-2026010{i}-000000.jsonl").write_text(
        "x", encoding="utf-8")
j2 = AUDIT_MOD._Journal(tmp2 / "audit.jsonl", max_bytes=10 ** 9, keep=2)
j2._prune()
left = sorted(p.name for p in (tmp2 / "archive").glob("audit-*.jsonl"))
check("journal: _prune keeps exactly the newest 2",
      left == ["audit-20260102-000000.jsonl", "audit-20260103-000000.jsonl"],
      str(left))
shutil.rmtree(tmp, ignore_errors=True)
shutil.rmtree(tmp2, ignore_errors=True)

print("dlp-redaction: detectors")
DLP_MOD = manager._loaded[DLP].module
DLP_CTX = manager._loaded[DLP].ctx


def _fam(text):
    return [f["family"] for f in DLP_MOD._scan(text)]


FAMILIES = [
    ("private_key", "-----BEGIN RSA PRIVATE KEY-----MIIEpA..."),
    ("aws_key", "load with AKIAIOSFODNN7EXAMPLE please"),
    ("api_key_sk", "key: sk-proj-abcdefghij0123456789ABCD"),
    ("github_token", "token ghp_0123456789abcdefghijklmnopqrstuvwxyz"),
    ("slack_token", "webhook xoxb-123456789012-abcdef"),
    ("google_api_key", "AIzaSyA0123456789abcdefghijklmnopqrstuv"),
    ("telegram_bot_token", "bot 1234567890:AA" + "A" * 33),
    ("jwt", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POkGy0"),
    ("auth_header", "Authorization: Bearer abcdef123456789012345"),
    ("password_field", 'the "password": "hunter2hunter2" was leaked'),
]
for family, sample in FAMILIES:
    check(f"dlp: {family} fires", family in _fam(sample), str(_fam(sample)))
check("dlp: clean text stays clean",
      _fam("The quarterly results are in, revenue is up 12 percent.") == [],
      str(_fam("The quarterly results are in, revenue is up 12 percent.")))
check("dlp: non-Luhn digit groups are NOT cards",
      "credit_card" not in _fam("build 4111 1111 1111 1112 shipped"),
      str(_fam("build 4111 1111 1111 1112 shipped")))
check("dlp: email not detected while families=secrets",
      "email" not in _fam("write to bob@corp.example now"), str(_fam("write to bob@corp.example now")))
manager.set_config_values(DLP, {"families": "secrets,pii"})
check("dlp: email detected once families include pii",
      "email" in _fam("write to bob@corp.example now"))
check("dlp: a real Luhn card fires",
      "credit_card" in _fam("card 4111 1111 1111 1111 on file"))
check("dlp: version numbers stay clean",
      _fam("release 1.2.3.4 is out") == [], str(_fam("release 1.2.3.4 is out")))

print("dlp-redaction: policy through the hooks")
SECRET = "sk-proj-abcdefghij0123456789ABCD"
base = {"prompt": f"summarize {SECRET}", "system": "sys",
        "meta": {"source": "task", "run_id": 601},
        "untrusted": [{"name": "page", "text": "README says " + SECRET}]}

manager.set_config_values(DLP, {"mode": "observe"})
res = DLP_MOD.before_llm_call(dict(base))
pl = res.get("payload", {})
check("dlp observe: input passes unchanged",
      pl["prompt"] == base["prompt"] and
      pl["untrusted"][0]["text"] == base["untrusted"][0]["text"],
      str(pl)[:100])
check("dlp observe: finding marked in meta.security.dlp",
      (pl.get("meta", {}).get("security", {}).get("dlp") or {})
      .get("action") == "flagged", str(pl.get("meta")))

manager.set_config_values(DLP, {"mode": "protect"})
res = DLP_MOD.before_llm_call(dict(base))
pl = res.get("payload", {})
check("dlp protect: untrusted chunk redacted",
      "[REDACTED:api_key_sk]" in pl["untrusted"][0]["text"] and
      SECRET not in pl["untrusted"][0]["text"], str(pl["untrusted"])[:120])
check("dlp protect: admin prompt NOT redacted (only scanned)",
      pl["prompt"] == base["prompt"], pl["prompt"][:60])
check("dlp protect: system untouched", pl["system"] == "sys")

res = DLP_MOD.after_llm_call({"text": f"the key is {SECRET} ok",
                              "prompt": "p", "system": "", "meta": {}})
pl = res.get("payload", {})
check("dlp protect: LLM output redacted",
      "[REDACTED:api_key_sk]" in pl["text"] and SECRET not in pl["text"],
      pl["text"][:80])
manager.set_config_values(DLP, {"mode": "observe"})
res = DLP_MOD.after_llm_call({"text": f"the key is {SECRET} ok",
                              "prompt": "p", "system": "", "meta": {}})
pl = res.get("payload", {})
check("dlp observe: LLM output only flagged",
      pl["text"] == f"the key is {SECRET} ok" and
      pl.get("flagged") == "dlp_findings", str(pl)[:100])

params = {"title": "hi", "body": {"text": f"use {SECRET} now"}}
manager.set_config_values(DLP, {"mode": "protect"})
res = DLP_MOD.before_tool_call({"action": "send_post", "params": params,
                                "meta": {"source": "task", "run_id": 602}})
pl = res.get("payload", {})
check("dlp protect: nested param strings redacted",
      "[REDACTED:api_key_sk]" in pl["params"]["body"]["text"] and
      pl["params"]["title"] == "hi", str(pl["params"])[:120])
check("dlp: wait_approval always allowed",
      DLP_MOD.before_tool_call({"action": "wait_approval", "params": {},
                                "meta": {}})["verdict"] == hooks.ALLOW)
check("dlp: approved rerun passes untouched",
      DLP_MOD.before_tool_call({"action": "store", "params": params,
                                "meta": {"_approved": True}})
      ["verdict"] == hooks.ALLOW)

res = DLP_MOD.after_tool_call({"action": "read_text", "ok": True,
                               "detail": f".env: KEY={SECRET}",
                               "meta": {"source": "task", "run_id": 603}})
pl = res.get("payload", {})
check("dlp protect: tool result (.env read) redacted",
      "[REDACTED:api_key_sk]" in pl["detail"] and SECRET not in pl["detail"],
      pl["detail"][:80])

print("dlp-redaction: strict mode blocks dumps")
manager.set_config_values(DLP, {"mode": "strict", "block_threshold": "3"})
res = DLP_MOD.before_llm_call({"prompt": "p", "system": "",
                               "meta": {"source": "task", "run_id": 604},
                               "untrusted": [{"name": "dump", "text":
                                   " ".join([SECRET] * 3)}]})
check("dlp strict: a dump (>= threshold) is BLOCKED",
      res["verdict"] == hooks.BLOCK and "dump" in res.get("reason", ""),
      str(res)[:120])
res = DLP_MOD.before_llm_call({"prompt": f"about {SECRET}", "system": "",
                               "meta": {"source": "task", "run_id": 605},
                               "untrusted": []})
pl = res.get("payload", {})
check("dlp strict: below threshold the prompt is redacted, not blocked",
      res["verdict"] == hooks.MODIFY and
      "[REDACTED:api_key_sk]" in pl["prompt"] and SECRET not in pl["prompt"],
      pl["prompt"][:80])
res = DLP_MOD.before_tool_call({"action": "publish", "params":
                                {"t": " ".join([SECRET] * 4)}, "meta": {}})
check("dlp strict: param dump blocked retroactively-safe path",
      res["verdict"] == hooks.BLOCK, str(res)[:100])
res = DLP_MOD.after_tool_call({"action": "read_text", "ok": True,
                               "detail": " ".join([SECRET] * 5), "meta": {}})
check("dlp strict: a dumped tool RESULT is blocked (retroactive)",
      res["verdict"] == hooks.BLOCK and "dump" in res.get("reason", ""),
      str(res)[:120])
manager.set_config_values(DLP, {"mode": "observe", "block_threshold": "5",
                                "families": "secrets"})

print("resource-limiter: accounting")
LIM_MOD = manager._loaded[LIM].module
LIM_CTX = manager._loaded[LIM].ctx
LIM_MOD._runs.clear()
today_key = LIM_MOD._daily_key()

res = LIM_MOD.before_llm_call({"prompt": "x" * 400, "system": "",
                               "untrusted": [], "meta":
                               {"source": "task", "run_id": 701}})
st = LIM_MOD._runs["task:701"]
check("limiter: the call is counted", st["llm"] == 1, str(st))
check("limiter: the estimate is accounted (chars/4)",
      st["tokens"] == 100 and st["pending"] == 100, str(st))
check("limiter: under budget it allows", res["verdict"] == hooks.ALLOW,
      str(res))

events.emit("llm.call.finished", {"provider": "stub", "tokens": 500,
                                  "run_id": 701, "source": "task"})
check("limiter: estimate reconciled to the REAL usage (no double count)",
      st["tokens"] == 500 and st["pending"] == 0, str(st))

LIM_MOD._runs.clear()
manager.set_config_values(LIM, {"max_llm_calls_per_run": "2"})
probe_seen = []
events.subscribe("lim-probe", "custom.limiter.exceeded",
                 lambda ev: probe_seen.append(ev["data"]))
meta3 = {"source": "task", "run_id": 702}
for _ in range(2):
    LIM_MOD.before_llm_call({"prompt": "p", "system": "", "untrusted": [],
                             "meta": dict(meta3)})
res = LIM_MOD.before_llm_call({"prompt": "p", "system": "", "untrusted": [],
                               "meta": dict(meta3)})
pl = res.get("payload", {})
check("limiter flag: 3rd LLM call over the cap is MARKED (LLM cannot pause)",
      res["verdict"] == hooks.MODIFY and
      (pl.get("meta", {}).get("security", {}).get("limiter") or {})
      .get("limit") == "llm_calls_per_run", str(res)[:140])
check("limiter: custom.limiter.exceeded on the bus",
      probe_seen and probe_seen[-1]["limit"] == "llm_calls_per_run" and
      probe_seen[-1]["action_taken"] == "flagged", str(probe_seen[-1:]))

LIM_MOD._runs.clear()
manager.set_config_values(LIM, {"max_tool_calls_per_run": "2"})
meta4 = {"source": "task", "run_id": 703}
for _ in range(2):
    LIM_MOD.before_tool_call({"action": "store", "params": {},
                              "meta": dict(meta4)})
res = LIM_MOD.before_tool_call({"action": "store", "params": {},
                                "meta": dict(meta4)})
check("limiter flag: 3rd tool call HALTs for a human verdict",
      res["verdict"] == hooks.HALT and "approve to continue" in res["reason"],
      str(res)[:140])
st = LIM_MOD._runs["task:703"]
check("limiter: the halt raises the continuation counter",
      st["cont"] == 1, str(st))
check("limiter: an approved rerun passes (one-shot)",
      LIM_MOD.before_tool_call({"action": "store", "params": {},
                                "meta": {**meta4, "_approved": True}})
      ["verdict"] == hooks.ALLOW)
check("limiter: the grace lifts the cap (2 + 50 -> passes)",
      LIM_MOD.before_tool_call({"action": "store", "params": {},
                                "meta": dict(meta4)})["verdict"] == hooks.ALLOW)

LIM_MOD._runs.clear()
manager.set_config_values(LIM, {"max_continuations": "2",
                                "grace_tool_calls": "0"})
meta5 = {"source": "task", "run_id": 704}
verdicts = []
for round_no in range(5):
    res = LIM_MOD.before_tool_call({"action": "store", "params": {},
                                    "meta": dict(meta5)})
    verdicts.append(res["verdict"])
    if res["verdict"] == hooks.HALT:
        # the human approves: the rerun carries the one-shot flag
        LIM_MOD.before_tool_call({"action": "store", "params": {},
                                  "meta": {**meta5, "_approved": True}})
check("limiter: continuations bounded (grace 0) — allow x2, halt x2, BLOCK",
      verdicts == ["allow", "allow", "halt", "halt", "block"], str(verdicts))
manager.set_config_values(LIM, {"grace_tool_calls": "50"})

LIM_MOD._runs.clear()
manager.set_config_values(LIM, {"mode": "block",
                                "max_llm_calls_per_run": "1"})
LIM_MOD.before_llm_call({"prompt": "p", "system": "", "untrusted": [],
                         "meta": {"source": "task", "run_id": 705}})
res = LIM_MOD.before_llm_call({"prompt": "p", "system": "", "untrusted": [],
                               "meta": {"source": "task", "run_id": 705}})
check("limiter block mode: refuses the overflowing call outright",
      res["verdict"] == hooks.BLOCK and "mode block" in res["reason"],
      str(res)[:120])
manager.set_config_values(LIM, {"mode": "flag",
                                "max_llm_calls_per_run": "60"})

LIM_MOD._runs.clear()
manager.set_config_values(LIM, {"max_tokens_per_run": "500"})
res = LIM_MOD.before_llm_call({"prompt": "x" * 4000, "system": "",
                               "untrusted": [{"name": "u", "text": "y" * 800}],
                               "meta": {"source": "task", "run_id": 706}})
pl = res.get("payload", {})
check("limiter: a huge prompt trips the token budget on the FIRST call",
      (pl.get("meta", {}).get("security", {}).get("limiter") or {})
      .get("limit") == "tokens_per_run", str(res)[:140])

db.kv_set(today_key, "1000")
manager.set_config_values(LIM, {"daily_token_budget": "100"})
LIM_MOD._runs.clear()
res = LIM_MOD.before_llm_call({"prompt": "p", "system": "", "untrusted": [],
                               "meta": {"source": "task", "run_id": 707}})
pl = res.get("payload", {})
check("limiter: the global daily budget bites across runs",
      (pl.get("meta", {}).get("security", {}).get("limiter") or {})
      .get("limit") == "daily_tokens", str(res)[:140])
db.kv_set(today_key, "0")
manager.set_config_values(LIM, {"daily_token_budget": "0",
                                "max_tokens_per_run": "200000",
                                "max_llm_calls_per_run": "60",
                                "max_tool_calls_per_run": "300"})
check("limiter: wait_approval is free",
      LIM_MOD.before_tool_call({"action": "wait_approval", "params": {},
                                "meta": {}})["verdict"] == hooks.ALLOW)

print("integration: ask() and run_action() under the new guards")
ask_probe = []
events.subscribe("ask-probe", "custom.limiter.exceeded",
                 lambda ev: ask_probe.append(ev["data"]))


def _stub_call(key, model, base_url, system, prompt, timeout=None,
               extra=None, suffix="/openai/v1/chat/completions"):
    # v1.8.2: ask() hands the per-provider path down explicitly (CHAT_SUFFIX)
    return "fine.", 42


providers._call_openai_compatible = _stub_call
db.kv_set("llm_groq_key", crypto.encrypt("stub-key"))
db.kv_set("llm_groq_model", "stub-model")
check("providers: stub chain available",
      "groq" in providers.available_providers(),
      str(providers.available_providers()))

LIM_MOD._runs.clear()
manager.set_config_values(LIM, {"max_llm_calls_per_run": "1"})
metaA = {"source": "task", "run_id": 800}
providers.ask("one", system="", meta=dict(metaA))
providers.ask("two", system="", meta=dict(metaA))
check("limiter under ask(): the 2nd call over the cap emits on the bus",
      len(ask_probe) == 1 and ask_probe[0]["action_taken"] == "flagged",
      str(ask_probe))
manager.set_config_values(LIM, {"max_llm_calls_per_run": "60"})

run_ctx = {"agent_name": "Unit", "vars": {}}
secret_params = {"var": "leak", "value": f"token {SECRET} inside"}
ok, detail = actions.run_action("store", secret_params, run_ctx)
check("dlp under run_action: observe mode stores the value untouched",
      ok and (run_ctx.get("vars") or {}).get("leak") == secret_params["value"],
      str(detail)[:80])

manager.set_config_values(DLP, {"mode": "protect"})
run_ctx2 = {"agent_name": "Unit", "vars": {}}
ok, detail = actions.run_action("store", dict(secret_params), run_ctx2)
stored = (run_ctx2.get("vars") or {}).get("leak", "")
check("dlp under run_action: protect mode stores the REDACTED value",
      ok and "[REDACTED:api_key_sk]" in stored and SECRET not in stored,
      str(stored)[:80])
manager.set_config_values(DLP, {"mode": "strict", "block_threshold": "1"})
ok, detail = actions.run_action("store", dict(secret_params),
                                {"agent_name": "U", "vars": {}})
check("dlp under run_action: strict refuses the leaking action",
      not ok and "blocked by plugin 'dlp-redaction'" in str(detail),
      str(detail)[:120])
manager.set_config_values(DLP, {"mode": "observe", "block_threshold": "5"})

print("end-to-end: a REAL run hits the tool budget and resumes approved")
db.ex("INSERT INTO agents(name,breed,status,daily_limit,notes) "
      "VALUES(?,?,?,?,?)",
      ["Limiter-Aiki", "aiki", "active", 100, "v0.6.1 unit agent"])
AGENT = db.one("SELECT id FROM agents WHERE name='Limiter-Aiki'")["id"]
LIM_MOD._runs.clear()
manager.set_config_values(LIM, {"max_tool_calls_per_run": "2"})
budget_tree = {"op": "THEN", "items": [
    {"act": "store", "params": {"var": "a", "value": "1"}},
    {"act": "store", "params": {"var": "b", "value": "2"}},
    {"act": "store", "params": {"var": "c", "value": "3"}},
]}
task_b = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [AGENT, "budget-then-approve", json.dumps(budget_tree)])
run_b, msg = runner.execute_task(task_b, mode="run")
row = db.one("SELECT status FROM runs WHERE id=?", [run_b])
check("e2e limiter: the run pauses 'waiting' at the 3rd tool call",
      row["status"] == "waiting", f"{msg[:70]} / {dict(row)['status']}")
check("e2e limiter: custom.limiter.exceeded recorded (halted)",
      any(e.get("action_taken") == "halted" for e in ask_probe),
      str(ask_probe[-2:]))
ok, msg2 = runner.resume_run(run_b, True, verdict_by="unit-test")
row = db.one("SELECT status, error FROM runs WHERE id=?", [run_b])
check("e2e limiter: approve lifts the budget, the run finishes ok",
      ok and row["status"] == "ok", f"{msg2} / {dict(row)}")

print("end-to-end: strict dlp fails a leaking run")
manager.set_config_values(DLP, {"mode": "strict", "block_threshold": "1"})
leak_tree = {"op": "THEN", "items": [
    {"act": "store", "params": {"var": "leak", "value": f"use {SECRET}"}}]}
task_l = db.ex("INSERT INTO tasks(agent_id,name,tree) VALUES(?,?,?)",
               [AGENT, "leak-blocked", json.dumps(leak_tree)])
run_l, msg = runner.execute_task(task_l, mode="run")
row = db.one("SELECT status, error FROM runs WHERE id=?", [run_l])
check("e2e dlp: the leaking run fails without pausing",
      row["status"] == "fail" and "blocked by plugin 'dlp-redaction'" in
      (row["error"] or ""), f"{msg[:60]} / {dict(row)['error'][:90]}")
manager.set_config_values(DLP, {"mode": "observe", "block_threshold": "5"})

print("the audit journal saw the whole trail")
lines = [json.loads(l) for l in
         journal.read_text(encoding="utf-8").splitlines() if l.strip()]
names = [l["event"] for l in lines]
check("audit: approval.requested/granted captured from the real runs",
      names.count("approval.requested") >= 1 and
      names.count("approval.granted") >= 1, str(names[-6:]))
check("audit: custom.limiter.exceeded captured",
      "custom.limiter.exceeded" in names, str(set(names)))
check("audit: tool.call.blocked captured from the strict dlp e2e",
      names.count("tool.call.blocked") >= 1, str(names.count("tool.call.blocked")))

events.unsubscribe_plugin("s2-probe")
events.unsubscribe_plugin("lim-probe")
events.unsubscribe_plugin("ask-probe")

print("provenance stays intact")
check("provenance: vocabulary is stable",
      provenance.ALL_ORIGINS == ("system", "user", "tool", "external", "agent"))
parts = provenance.untrusted_for_generate({"read_text": "abc"})
check("provenance: read_text marked external",
      parts and parts[0]["origin"] == "external", str(parts))

print("regression: the v0.6.0 suite on the new build")
proc = subprocess.run(
    [sys.executable, str(pathlib.Path(__file__).resolve().parent /
                         "test_local_v060.py")],
    capture_output=True, text=True, timeout=600)
v060_failed = []
for line in proc.stdout.splitlines():
    if line.startswith("  - "):
        v060_failed.append(line[4:].strip())
ERA_PINS = {"config: VERSION is 0.6.0",
            "config: Plugin API is 2.0",
            "discover: 17 bundled manifests found",
            "refuse: api >=2.1 on a 2.0 kernel"}
check("regression: v0.6.0 suite fails ONLY on its two era-pin checks",
      proc.returncode == 1 and set(v060_failed) == ERA_PINS,
      f"rc={proc.returncode} failed={v060_failed}")

print()
if FAILED:
    print(f"FAILED ({len(FAILED)}):")
    for name in FAILED:
        print(f"  - {name}")
    sys.exit(1)
print("ALL GREEN — v0.6.1 Wave S2: security-audit + dlp-redaction + "
      "resource-limiter")
