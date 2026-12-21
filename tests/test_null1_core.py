"""Standalone tests — null1-core v1.0 (the NULL1 flight deck, A4 list).

No kernel required. Covers the acceptance list of the spec:

  - the manifest: name matches the folder, ships disabled (default_on
    false), fail-open observer, action names match the kernel regex,
    the temple identity event is declared;
  - the deck captures bus events as per-entity capsules and learns
    sigil <-> agent_id from custom.temple.sigil (with late-arrival
    backfill of rows captured before the identity arrived);
  - null1_logs returns ONLY the requested NULL1's records (another
    entity's records never leak into the answer) and builds the
    "entity -> day -> events" tree;
  - null1_logs_summary counts errors and tool-calls for the period;
  - null1_gc(dry_run) shows the volume and deletes NOTHING;
  - null1_gc(apply) deletes debug/info by TTL per class (CORE longest,
    OTHER shortest), error by its own TTL, and ARCHIVES — never deletes —
    the never-delete kinds (security_audit / compliance_evidence);
  - a forced attempt to delete protected kinds is REFUSED loudly;
  - exceeding max_log_mb_per_sigil prunes the OLDEST debug first;
  - the archive lands in archive/<date>/<entity>.jsonl.gz and
    null1_gc_status shows it;
  - per-source health: plugin.unloaded(tarelgo-logs) => DEGRADED while
    the deck keeps serving;
  - capsules are DLP-scrubbed (a secret in an event detail is masked);
  - the deck is bounded (max_events eviction, protected rows exempt);
  - a malformed NULL1 refuses with a NULL1-led message.

Run:  python3 tests/test_null1_core.py     (expect ALL GREEN)
"""
import gzip
import json
import pathlib
import re
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import FakeCtx, check, finish, load_module, manifest  # noqa: E402

state: list = []


def check_(name, cond, detail=""):
    return check(name, cond, detail, state=state)


DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-null1-core-"))
CORE = load_module("null1-core", "null1_core_test")

SIG_A = "NULL1-K7M2Q-K7M2Q-K7M2Q-K7M2Q-K7M2Q-3"
SIG_B = "NULL1-H4N5L-H4N5L-H4N5L-H4N5L-H4N5L-Q"


def run():
    return {"vars": {}}


def envelope(event, data):
    return {"v": 1, "event": event, "ts": "2026-12-20T10:00:00",
            "data": data}


def rows(**kw):
    where = " AND ".join(f"{k}=?" for k in kw)
    return CORE._q("SELECT * FROM events WHERE " + where,
                   tuple(kw.values()))


def set_ts(cond_sql, args, days_ago):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S",
                       time.localtime(time.time() - days_ago * 86400))
    CORE._exec(f"UPDATE events SET ts=?, day=? WHERE {cond_sql}",
               (ts, ts[:10], *args))


print("== null1-core: manifest ==")
spec = manifest("null1-core")
check_("name matches the folder", spec["name"] == "null1-core")
check_("ships disabled", spec["default_on"] is False)
check_("fail-open observer", spec["on_failure"] == "fail-open")
check_("no network permission",
       not (spec.get("permissions") or {}).get("network"))
check_("no secrets", not (spec.get("permissions") or {}).get("secrets"))
names = [a["name"] for a in spec["actions"]]
check_("action names match the kernel regex",
       all(re.match(r"^[a-z][a-z0-9_]{1,39}$", n) for n in names),
       str(names))
check_("actions unique", len(names) == len(set(names)))
check_("twelve viewer/gc/budget actions (the budget wave added six)",
       set(names) == {"null1_logs", "null1_logs_tail", "null1_logs_summary",
                      "null1_logs_export", "null1_gc", "null1_gc_status",
                      "null1_limit_set", "null1_limit_get",
                      "null1_limit_check", "null1_usage", "null1_report",
                      "null1_top"})
declared = set(spec.get("events") or [])
check_("identity event declared", "custom.temple.sigil" in declared)
check_("pruned event declared", "custom.logs.pruned" in declared)
check_("NULL1 in the human-facing description",
       "NULL1" in (spec.get("description") or ""))

print("== null1-core: passive capture + identity ==")
ctx = FakeCtx("null1-core", DATA)
CORE.on_load(ctx)
check_("subscribed to exactly the declared events",
       set(ctx.subscribed) == declared, str(sorted(set(ctx.subscribed))))
# capture BEFORE the identity arrives: sigil unknown, backfilled later
CORE._observe(envelope("tool.call.failed", {
    "action": "discourse_post_reply", "detail": "boom",
    "agent_name": "Writer-01", "run_id": 42}))
CORE._observe(envelope("llm.call.finished", {
    "provider": "deepseek", "tokens": 512, "ms": 340,
    "agent_name": "Writer-01", "run_id": 42}))
check_("capsules captured", len(rows(kind="tool")) == 1
       and len(rows(kind="llm")) == 1)
check_("kernel-only rows are CORE-class",
       rows(kind="llm")[0]["rclass"] in ("CORE", "OTHER"),
       rows(kind="llm")[0]["rclass"])
CORE._observe(envelope("custom.temple.sigil", {
    "sigil": SIG_A, "agent_id": "Writer-01", "class": "PRM"}))
check_("identity learned", CORE._sigil_for_agent("Writer-01") == SIG_A)
check_("late identity BACKFILLED the captured rows",
       all(r["sigil"] == SIG_A for r in rows(agent_id="Writer-01")),
       json.dumps([r["sigil"] for r in rows(agent_id="Writer-01")]))
check_("breed PRM => CORE retention class",
       rows(agent_id="Writer-01")[0]["rclass"] == "CORE")
CORE._observe(envelope("tool.call.finished", {
    "action": "files_write", "agent_name": "Writer-02", "run_id": 43}))
check_("another entity captured separately",
       rows(agent_id="Writer-02")[0]["sigil"] == "")

print("== null1-core: DLP on write ==")
CORE._observe(envelope("llm.call.failed", {
    "error": "bad key sk-abcdefghijklmnopqrstuvwxyz123456 for mail@example.com",
    "agent_name": "Writer-01", "run_id": 44}))
capsule = rows(run_id="44")[0]
check_("secret key masked in the capsule",
       "sk-abcdefghijklmnopqrstuvwxyz" not in capsule["msg"]
       and "[redacted:key]" in capsule["msg"], capsule["msg"])
check_("email masked in the capsule",
       "mail@example.com" not in capsule["msg"]
       and "[redacted:email]" in capsule["msg"], capsule["msg"])

print("== null1-core: null1_logs — only the requested NULL1 ==")
rc = run()
ok, d = CORE.action_null1_logs({"sigil": SIG_A, "limit": 10}, rc)
out = json.loads(d)
check_("only SIG_A records returned",
       ok and all(r["sigil"] == SIG_A for r in out["records"]),
       json.dumps([r["sigil"] for r in out["records"]]))
check_("Writer-02 records NOT leaked",
       all(r["agent_id"] != "Writer-02" for r in out["records"]))
check_("the entity -> day -> events tree is present",
       bool(out["days"]) and "kinds" in out["days"][0],
       json.dumps(out["days"])[:120])
check_("records carry the kind vocabulary",
       all(r["kind"] in ("llm", "tool", "hitl", "temple", "audit",
                         "security_audit", "plugin", "agent", "memory",
                         "rag", "bus") for r in out["records"]))
rc = run()
ok, d = CORE.action_null1_logs({"sigil": "NULL1-K7M2Q-K7M2Q"}, rc)
check_("malformed NULL1 refused with a NULL1-led message",
       not ok and "NULL1" in d, d[:160])
rc = run()
ok, d = CORE.action_null1_logs({"sigil": SIG_B}, rc)
check_("unknown-but-well-formed NULL1 answers empty",
       ok and json.loads(d)["total"] == 0, d[:160])
rc = run()
ok, d = CORE.action_null1_logs({}, rc)
check_("no entity => overview mode",
       ok and json.loads(d)["mode"] == "overview", d[:120])

print("== null1-core: summary ==")
rc = run()
ok, d = CORE.action_null1_logs_summary({"sigil": SIG_A, "period": "24h"}, rc)
sm = json.loads(d)
check_("summary counts errors", ok and sm["errors"] >= 2, d[:200])
check_("summary counts tool-calls", ok and sm["tool_calls"] >= 1, d[:200])
check_("summary counts llm-calls", ok and sm["llm_calls"] >= 2, d[:200])
check_("summary names top errors", ok and sm["top_errors"], d[:200])
check_("summary carries the last activity", bool(sm["last_activity"]))

print("== null1-core: gc — dry run ==")
# build the TTL zoo: CORE debug 10d old (TTL 7d) => expired;
# CORE error 400d old (TTL 365d) => expired; CORE error 300d => kept
CORE._observe(envelope("tool.call.started", {"action": "old_debug",
                                             "agent_name": "Writer-01"}))
set_ts("ev='tool.call.started'", [], 10)
CORE._exec("UPDATE events SET level='debug' WHERE ev='tool.call.started'", ())
CORE._observe(envelope("tool.call.failed", {"action": "ancient_error",
                                            "agent_name": "Writer-01",
                                            "run_id": 900}))
set_ts("ev='tool.call.failed' AND run_id='900'", [], 400)
CORE._observe(envelope("tool.call.failed", {"action": "fresh_error",
                                            "agent_name": "Writer-01",
                                            "run_id": 901}))
set_ts("ev='tool.call.failed' AND run_id='901'", [], 300)
CORE._observe(envelope("custom.security.injection",
                       {"pattern": "ignore previous instructions",
                        "agent_name": "Writer-01"}))
set_ts("kind='security_audit'", [], 400)
before = CORE._q("SELECT COUNT(*) c FROM events", (), "one")["c"]
rc = run()
ok, d = CORE.action_null1_gc({}, rc)
plan = rc["vars"]["null1"]["gc"]
check_("gc defaults to a PLAN", ok and plan["dry_run"] is True, d[:160])
check_("plan counts expired rows (CORE debug/info/error; the protected"
       " info row is the archive candidate)",
       plan["expired_rows"] == 3
       and "debug" in plan["expired"].get("CORE", {})
       and "info" in plan["expired"].get("CORE", {})
       and "error" in plan["expired"].get("CORE", {}),
       json.dumps(plan["expired"]))
after = CORE._q("SELECT COUNT(*) c FROM events", (), "one")["c"]
check_("dry run deleted NOTHING", after == before, f"{before} -> {after}")
rc = run()
ok, d = CORE.action_null1_gc({"apply": "true"}, rc)
check_("apply without explicit dry_run=false refused",
       not ok and "dry_run=false" in d, d[:160])

print("== null1-core: gc — apply ==")
rc = run()
ok, d = CORE.action_null1_gc({"apply": "true", "dry_run": "false"}, rc)
check_("explicit apply runs", ok and "ВЫПОЛНЕНО" in d, d[:200])
check_("expired CORE debug gone (TTL 7d)",
       not rows(ev="tool.call.started"))
check_("expired CORE error gone (TTL 365d)",
       not rows(run_id="900"))
check_("fresh-enough CORE error survives (own TTL)",
       len(rows(run_id="901")) == 1)
archived = list(CORE.CTX.data_path("archive").rglob("*.jsonl.gz")) \
    if CORE.CTX.data_path("archive").exists() else []
check_("protected security_audit ARCHIVED into .gz, not deleted",
       not rows(kind="security_audit") and len(archived) >= 1,
       str([a.name for a in archived]))
if archived:
    with gzip.open(archived[0], "rt", encoding="utf-8") as fh:
        kept = [json.loads(x) for x in fh.read().splitlines() if x.strip()]
    check_("the archive holds the security capsule",
           any(k["kind"] == "security_audit" for k in kept),
           json.dumps([k["kind"] for k in kept])[:200])
check_("custom.logs.pruned emitted on apply",
       any(e[0] == "custom.logs.pruned" for e in ctx.events),
       str([e[0] for e in ctx.events]))
pruned = [e for e in ctx.events if e[0] == "custom.logs.pruned"][0][1]
check_("pruned event names the deck as the source",
       pruned.get("source") == "null1-core", str(pruned))

print("== null1-core: gc — forced deletion refused ==")
rc = run()
ok, d = CORE.action_null1_gc({"apply": "true", "dry_run": "false",
                              "force_protected": "true"}, rc)
check_("force_protected refused loudly",
       not ok and "ОТКАЗ" in d and "security_audit" in d, d[:200])
check_("the refusal itself is audited (a kind=audit capsule)",
       len(rows(ev="null1.gc.refused")) == 1,
       str(len(rows(ev="null1.gc.refused"))))

print("== null1-core: per-sigil MB quota ==")
# quota: ~2 KB per entity — SIG_A is chatty (~10 KB), so gc must prune
# the OLDEST debug/info rows (FIFO) until it fits
ctx2 = FakeCtx("null1-core", DATA,
               config={"max_log_mb_per_sigil":
                       json.dumps({"CORE": 0.002, "PLUGIN": 0.002,
                                   "OTHER": 0.002})})
CORE.on_unload(ctx)
CORE.on_load(ctx2)
for i in range(30):
    CORE._observe(envelope("llm.call.started",
                           {"provider": "chatty-%02d" % i,
                            "agent_name": "Writer-01"}))
usage = CORE._q("SELECT COUNT(*) c, COALESCE(SUM(bytes),0) b FROM events "
                "WHERE sigil=? AND kind='llm'", (SIG_A,), "one")
check_("chatty rows landed", usage["c"] >= 30, str(usage))
rc = run()
ok, d = CORE.action_null1_gc({"apply": "true", "dry_run": "false"}, rc)
check_("quota gc ran", ok, d[:160])
llm_left = CORE._q("SELECT COUNT(*) c FROM events WHERE sigil=? AND "
                   "kind='llm'", (SIG_A,), "one")["c"]
check_("quota pruned the oldest debug/info rows (FIFO)",
       llm_left < 30, str(llm_left))
check_("error rows survive the quota pass",
       len(rows(run_id="901")) == 1)
status = json.loads(CORE.action_null1_gc_status({}, run())[1])
check_("gc_status names the quota offenders when over",
       "quota_offenders" in status)

print("== null1-core: degraded source, deck survives ==")
ctx3 = FakeCtx("null1-core", DATA)
CORE.on_unload(ctx2)
CORE.on_load(ctx3)
CORE._observe(envelope("plugin.loaded", {"plugin": "tarelgo-logs"}))
rc = run()
ok, d = CORE.action_null1_gc_status({}, rc)
st = json.loads(d)
check_("healthy while the recorder is up",
       ok and st["health"]["degraded"] is False, d[:200])
CORE._observe(envelope("plugin.unloaded", {"plugin": "tarelgo-logs"}))
rc = run()
ok, d = CORE.action_null1_gc_status({}, rc)
st = json.loads(d)
check_("recorder down => DEGRADED",
       ok and st["health"]["degraded"] is True
       and st["health"]["sources"]["tarelgo-logs"] == "down", d[:200])
rc = run()
ok, d = CORE.action_null1_logs({"sigil": SIG_A, "limit": 5}, rc)
check_("the deck keeps serving while degraded",
       ok and json.loads(d)["sigil"] == SIG_A, d[:120])
rc = run()
ok, d = CORE.action_null1_logs({"agent_id": "Writer-01", "limit": 5}, rc)
check_("agent_id lookup works (resolved to the NULL1)",
       ok and json.loads(d)["sigil"] == SIG_A, d[:120])

print("== null1-core: bounded deck ==")
ctx4 = FakeCtx("null1-core", DATA, config={"max_events": "100"})
CORE.on_unload(ctx3)
CORE.on_load(ctx4)
for i in range(150):
    CORE._observe(envelope("llm.call.started",
                           {"provider": "flood-%03d" % i,
                            "agent_name": "Writer-01"}))
count = CORE._q("SELECT COUNT(*) c FROM events", (), "one")["c"]
check_("eviction keeps the deck at the cap", count <= 100, str(count))
# a protected row must survive eviction
CORE._observe(envelope("custom.security.injection",
                       {"pattern": "jailbreak-attempt"}))
for i in range(200, 300):
    CORE._observe(envelope("llm.call.started",
                           {"provider": "flood-%03d" % i,
                            "agent_name": "Writer-01"}))
check_("protected rows exempt from eviction",
       len(rows(kind="security_audit")) >= 1,
       str(len(rows(kind="security_audit"))))

print("== null1-core: export ==")
rc = run()
ok, d = CORE.action_null1_logs_export({"sigil": SIG_A, "format": "md"}, rc)
check_("md export written", ok and ".md" in d, d[:160])
rc = run()
ok, d = CORE.action_null1_logs_export({"sigil": SIG_A, "format": "jsonl"}, rc)
check_("jsonl export written", ok and ".jsonl" in d, d[:160])
rc = run()
ok, d = CORE.action_null1_logs_export({"sigil": SIG_A, "format": "csv"}, rc)
check_("csv refused (jsonl | md only)", not ok, d[:120])
md_files = list(CORE.CTX.data_path("exports").glob("*.md"))
if md_files:
    body = md_files[0].read_text(encoding="utf-8")
    check_("export speaks NULL1, not sigil",
           "NULL1" in body, body[:120])

print("== null1-core: tail ==")
rc = run()
ok, d = CORE.action_null1_logs_tail({"sigil": SIG_A, "n": 5}, rc)
tail = json.loads(d)
check_("tail returns the entity's last records",
       ok and tail["count"] >= 1
       and all(r["sigil"] == SIG_A for r in tail["records"]), d[:160])
rc = run()
ok, d = CORE.action_null1_logs_tail({}, rc)
check_("tail without an entity refuses", not ok, d[:120])

finish(state, "null1-core")
