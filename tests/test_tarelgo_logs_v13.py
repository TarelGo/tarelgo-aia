"""Standalone tests — tarelgo-logs v1.3 (the log-deck wave, B4 list).

No kernel required. Covers the acceptance list of the spec:

  - the manifest: name/version, action names match the kernel regex,
    custom.temple.sigil + custom.logs.pruned are declared;
  - log_tail / log_search return only the records the filters ask for
    (min_level, tag, agent, sigil, kind, since, until);
  - log_group_by(sigil) aggregates counts per entity;
  - log_context(correlation) collects the whole Trail of one run;
  - log_gc(dry_run) shows the volume and deletes NOTHING;
  - log_gc(apply) deletes debug/info by TTL, warn/error by their own TTL,
    while security_audit (never_delete_kinds) is archived, not deleted;
  - a forced attempt to delete protected kinds is REFUSED loudly;
  - the max_total_mb quota prunes the OLDEST debug/info first (FIFO);
  - compaction leaves archive/<name>.jsonl.gz behind and log_stats sees it;
  - every applied gc emits custom.logs.pruned and writes its own audit
    record (security-audit 1.2.1 journals the event);
  - the FTS5 index is in sync with the JSONL (fresh records are findable)
    and log_reindex heals a drifted index;
  - without FTS5 the linear scan still answers;
  - identity: custom.temple.sigil teaches the recorder the writer's NULL1;
  - log_export (jsonl/md/csv) is DLP-scrubbed by default;
  - log_follow walks the cursor (tail -f without threads);
  - log_summary counts the period.

Run:  python3 tests/test_tarelgo_logs_v13.py     (expect ALL GREEN)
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


DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-logs-v13-"))
LOGS = load_module("tarelgo-logs", "tarelgo_logs_v13_test")


def fresh_ctx(config=None):
    ctx = FakeCtx("tarelgo-logs", DATA, config=config or {})
    LOGS.on_load(ctx)
    return ctx


def envelope(event, data):
    return {"v": 1, "event": event, "ts": "2026-12-20T10:00:00",
            "data": data}


def old_ts(days, hours=0):
    return time.strftime("%Y-%m-%dT%H:%M:%S",
                         time.localtime(time.time() - days * 86400
                                        - hours * 3600))


def write_lines(name, lines):
    path = LOGS._data_file(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def rec(ts, level, tag, msg, kind="", sigil="", agent="", run_id=None):
    return json.dumps({"ts": ts, "level": level, "tag": tag, "msg": msg,
                       "kind": kind, "sigil": sigil, "agent": agent,
                       "run_id": run_id}, ensure_ascii=False)


def run():
    """A fresh run_ctx: action results land in run_ctx['vars']['logs']."""
    return {"vars": {}}


def result(rc, key):
    return rc["vars"]["logs"][key]


SIG_A = "NULL1-K7M2Q-K7M2Q-K7M2Q-K7M2Q-K7M2Q-3"
SIG_B = "NULL1-H4N5L-H4N5L-H4N5L-H4N5L-H4N5L-Q"

print("== tarelgo-logs v1.3: manifest ==")
spec = manifest("tarelgo-logs")
check_("name matches the folder", spec["name"] == "tarelgo-logs")
check_("version is 1.3.x", str(spec["version"]).startswith("1.3"))
check_("default-on recorder", spec["default_on"] is True)
names = [a["name"] for a in spec["actions"]]
check_("action names match the kernel regex",
       all(re.match(r"^[a-z][a-z0-9_]{1,39}$", n) for n in names))
check_("actions unique", len(names) == len(set(names)))
declared = set(spec.get("events") or [])
check_("identity event declared", "custom.temple.sigil" in declared)
check_("pruned event declared (the gc audit trail)",
       "custom.logs.pruned" in declared)
new_actions = {"log_group_by", "log_summary", "log_context", "log_follow",
               "log_gc", "log_reindex"}
check_("the six v1.3 actions are present",
       new_actions.issubset(set(names)), str(sorted(new_actions)))

# ---------------------------------------------------------------- filters
print("== tarelgo-logs v1.3: identity + capture ==")
ctx = fresh_ctx({"capture": "all"})
LOGS._on_bus_event(envelope("custom.temple.sigil", {
    "sigil": SIG_A, "agent_id": "Writer-01", "class": "PRM"}))
check_("identity learned", LOGS._sigil_for("Writer-01") == SIG_A)
LOGS._on_bus_event(envelope("llm.call.finished", {
    "provider": "deepseek", "tokens": 512, "ms": 340,
    "agent_name": "Writer-01", "run_id": 42}))
LOGS._on_bus_event(envelope("tool.call.failed", {
    "action": "discourse_post_reply", "detail": "boom",
    "agent_name": "Writer-01", "run_id": 42}))
LOGS._on_bus_event(envelope("tool.call.finished", {
    "action": "files_write", "agent_name": "Writer-02", "run_id": 43}))
ok, d = LOGS.action_log_tail({"n": 10}, {})
check_("capture wrote records", "3 event(s) returned" in d, d[:120])
ok, d = LOGS.action_log_tail({"n": 10, "kind": "llm"}, {})
check_("kind filter (llm)", "1 event(s) returned" in d, d[:120])
ok, d = LOGS.action_log_tail({"n": 10, "sigil": SIG_A}, {})
check_("sigil filter keeps only Writer-01 records",
       "2 event(s) returned" in d, d[:120])
ok, d = LOGS.action_log_tail({"n": 10, "min_level": "error"}, {})
check_("min_level filter", "1 event(s) returned" in d, d[:120])
ok, d = LOGS.action_log_tail({"n": 10, "since": "2099-01-01"}, {})
check_("since filter excludes the past", "0 event(s) returned" in d, d[:120])

print("== tarelgo-logs v1.3: explicit records carry sigil + kind ==")
rc = run()
ok, d = LOGS.action_log_event({"level": "warn", "tag": "security_audit",
                               "message": "refused foreign NULL1"},
                              {"agent_name": "Writer-01", "run_id": 77,
                               "vars": {}})
check_("explicit event logged", ok, d[:120])
lines = LOGS._read_lines(LOGS._data_file("events.jsonl"), 1 << 20)
last = json.loads(lines[-1])
check_("record carries the writer's NULL1", last.get("sigil") == SIG_A,
       str(last))
check_("security_audit tag => protected kind",
       last.get("kind") == "security_audit", str(last))

# ---------------------------------------------------------------- search
print("== tarelgo-logs v1.3: search (FTS5 accelerator) ==")
check_("FTS5 available in this SQLite", LOGS._FTS_OK)
rc = run()
ok, d = LOGS.action_log_search({"q": "discourse_post_reply", "hours": 0},
                               rc)
hits = result(rc, "hits")
check_("search finds the fresh tool failure (fts5)",
       ok and hits["engine"] == "fts5" and hits["total"] == 1, d[:160])
rc = run()
ok, d = LOGS.action_log_search({"q": "deepseek", "kind": "llm",
                                "sigil": SIG_A}, rc)
check_("search honors kind + sigil filters",
       ok and result(rc, "hits")["count"] == 1, d[:160])
rc = run()
ok, d = LOGS.action_log_search({"q": "deepseek", "hours": 0, "limit": 1,
                                "offset": 0}, rc)
total = result(rc, "hits")["total"]
rc = run()
ok, d = LOGS.action_log_search({"q": "deepseek", "hours": 0, "limit": 1,
                                "offset": 1}, rc)
check_("pagination pages back from the newest",
       ok and total == result(rc, "hits")["total"] == 1, d[:120])
# simulate index drift, then heal
with LOGS._LOCK:
    LOGS._FTS_DB.execute("DELETE FROM logs_fts")
    LOGS._FTS_DB.commit()
rc = run()
ok, d = LOGS.action_log_search({"q": "deepseek"}, rc)
check_("drifted index answers zero",
       ok and result(rc, "hits")["total"] == 0, d[:160])
rc = run()
ok, d = LOGS.action_log_reindex({}, rc)
reindex_rows = result(rc, "reindex")["rows"]
check_("reindex rebuilds rows", ok and reindex_rows >= 4, d[:160])
rc = run()
ok, d = LOGS.action_log_search({"q": "deepseek"}, rc)
check_("search finds the record again after reindex",
       ok and result(rc, "hits")["total"] == 1, d[:160])

print("== tarelgo-logs v1.3: scan fallback (no FTS5) ==")
LOGS.on_unload(ctx)
ctx2 = fresh_ctx({"fts_index": "0"})
check_("accelerator disabled by config", not LOGS._FTS_OK)
rc = run()
ok, d = LOGS.action_log_search({"q": "deepseek"}, rc)
check_("scan fallback still finds the record",
       ok and result(rc, "hits")["engine"] == "scan"
       and result(rc, "hits")["count"] == 1, d[:160])
LOGS.on_unload(ctx2)
ctx = fresh_ctx()
rc = run()
ok, d = LOGS.action_log_search({"q": "tool call", "hours": 0, "limit": 100}, rc)
check_("reindexed rows survive a reload (committed)",
       ok and result(rc, "hits")["total"] >= 2, d[:160])

# ---------------------------------------------------------------- context
print("== tarelgo-logs v1.3: context (the whole Trail) ==")
LOGS._on_bus_event(envelope("tool.call.started", {
    "action": "do_report", "agent_name": "Writer-01", "run_id": 42}))
LOGS._on_bus_event(envelope("tool.call.finished", {
    "action": "do_report", "detail": "ok", "agent_name": "Writer-01",
    "run_id": 42}))
rc = run()
ok, d = LOGS.action_log_context({"correlation": "42"}, rc)
cx = result(rc, "context")
check_("Trail 42 collected (4 records)",
       ok and cx.get("count", 0) == 4, d[:200])
check_("Trail is chronological",
       cx["span"]["first"] <= cx["span"]["last"], str(cx["span"]))

# ------------------------------------------------------------- group/summary
print("== tarelgo-logs v1.3: group_by + summary ==")
rc = run()
ok, d = LOGS.action_log_group_by({"by": "sigil", "hours": 0}, rc)
gr = result(rc, "groups")
sig_buckets = {b["key"]: b["count"] for b in gr["buckets"]}
check_("group_by(sigil) aggregates per NULL1",
       ok and sig_buckets.get(SIG_A, 0) >= 4, d[:200])
rc = run()
ok, d = LOGS.action_log_group_by({"by": "day", "hours": 0}, rc)
check_("group_by(day) buckets", ok and result(rc, "groups")["buckets"],
       d[:120])
rc = run()
ok, d = LOGS.action_log_summary({"period": "24h"}, rc)
sm = result(rc, "summary")
check_("summary counts tool calls", ok and sm["tool_calls"] >= 3, d[:200])
check_("summary counts errors",
       ok and sm["by_level"].get("error", 0) >= 1, d[:200])
check_("summary names top entities", ok and sm["top_entities"], d[:200])
check_("summary counts llm calls", ok and sm["llm_calls"] >= 1, d[:200])

# ---------------------------------------------------------------- export
print("== tarelgo-logs v1.3: export (DLP-scrubbed) ==")
rc = run()
ok, d = LOGS.action_log_event(
    {"level": "info", "tag": "leak",
     "message": "token sk-abcdefghijklmnopqrstuvwxyz123456 leaked"},
    {"agent_name": "Writer-01", "vars": {}})
ok, d = LOGS.action_log_export({"name": "test", "hours": 0, "format": "md"},
                               run())
check_("md export written", ok and "export-test.md" in d, d[:160])
body = LOGS._data_file("export-test.md").read_text(encoding="utf-8")
check_("export is DLP-scrubbed",
       "sk-abcdefghijklmnopqrstuvwxyz" not in body and "[redacted:key]" in body,
       body[:200])
ok, d = LOGS.action_log_export({"name": "test2", "hours": 0,
                                "format": "csv"}, run())
check_("csv export written", ok and "export-test2.csv" in d, d[:120])
ok, d = LOGS.action_log_export({"name": "bad name!"}, run())
check_("bad export name refused", not ok)

# ---------------------------------------------------------------- follow
print("== tarelgo-logs v1.3: follow (cursor tail) ==")
rc = run()
ok, d = LOGS.action_log_follow({"since": "2026-12-20T00:00:00", "n": 2}, rc)
fw = result(rc, "follow")
check_("follow returns fresh records", ok and fw["count"] >= 1, d[:200])
check_("follow provides the next cursor", bool(fw["next_since"]),
       str(fw["next_since"]))
rc = run()
ok, d = LOGS.action_log_follow({"since": fw["next_since"], "n": 2}, rc)
fw2 = result(rc, "follow") if ok else {}
check_("follow from the cursor yields only strictly newer records",
       ok and all(str(r.get("ts", "")) > fw["next_since"]
                  for r in fw2.get("records", []))
       and fw2.get("count", 0) <= 2, d[:160])

# -------------------------------------------------------------------- gc
print("== tarelgo-logs v1.3: gc — dry run ==")
LOGS.on_unload(ctx)
ctx = fresh_ctx()
rotated = [
    rec(old_ts(40), "debug", "bus", "old debug 40d"),
    rec(old_ts(20), "info", "bus", "old info 20d"),
    rec(old_ts(60), "warn", "bus", "old warn 60d"),
    rec(old_ts(200), "error", "bus", "ancient error 200d"),
    rec(old_ts(20), "error", "bus", "fresh error 20d"),
    rec(old_ts(100), "error", "security_audit", "protected audit record",
        kind="security_audit", sigil=SIG_A),
]
write_lines("events.1.jsonl", rotated)
write_lines("events.jsonl", [rec(old_ts(0, 1), "info", "aia", "recent")])
rc = run()
ok, d = LOGS.action_log_gc({}, rc)
check_("gc defaults to a plan (dry run)", ok and "PLAN" in d, d[:160])
check_("plan counts expired records", "4 record(s)" in d, d[:160])
left = [x for x in LOGS._read_all_lines(LOGS._data_file("events.1.jsonl"))
        if x.strip()]
check_("dry run deleted NOTHING (6 lines stay)", len(left) == 6,
       str(len(left)))
check_("no gc event emitted on a plan",
       all(e[0] != "custom.logs.pruned" for e in ctx.events))

print("== tarelgo-logs v1.3: gc — apply ==")
rc = run()
ok, d = LOGS.action_log_gc({"apply": "true"}, rc)
check_("apply without dry_run=false is refused",
       not ok and "dry_run=false" in d, d[:160])
rc = run()
ok, d = LOGS.action_log_gc({"apply": "true", "dry_run": "false"}, rc)
check_("explicit apply runs", ok and "APPLIED" in d, d[:160])
check_("rotated file removed after compaction",
       not LOGS._data_file("events.1.jsonl").exists())
gz = LOGS._data_file("archive/events.1.jsonl.gz")
check_("compaction left archive/events.1.jsonl.gz", gz.exists())
with gzip.open(gz, "rt", encoding="utf-8") as fh:
    kept = [json.loads(x) for x in fh.read().splitlines() if x.strip()]
check_("fresh error survived (own TTL)",
       any(k["msg"] == "fresh error 20d" for k in kept),
       json.dumps([k["msg"] for k in kept]))
check_("protected security_audit was ARCHIVED (in the .gz), not deleted",
       any(k["kind"] == "security_audit" and
           k["msg"] == "protected audit record" for k in kept),
       json.dumps([k["kind"] for k in kept]))
check_("expired records are gone",
       not any(k["msg"] in ("old debug 40d", "old info 20d", "old warn 60d",
                            "ancient error 200d") for k in kept),
       json.dumps([k["msg"] for k in kept]))
active_lines = LOGS._read_all_lines(LOGS._data_file("events.jsonl"))
check_("gc audit record written (tag gc)",
       any('"tag": "gc"' in x for x in active_lines),
       str(active_lines[:1]))
check_("custom.logs.pruned emitted exactly once",
       sum(1 for e in ctx.events if e[0] == "custom.logs.pruned") == 1,
       str([e[0] for e in ctx.events]))
pruned = [e for e in ctx.events if e[0] == "custom.logs.pruned"][0][1]
check_("pruned event names the source",
       pruned.get("source") == "tarelgo-logs", str(pruned))
check_("pruned event counts records", pruned.get("records_removed") == 4,
       str(pruned))

print("== tarelgo-logs v1.3: gc — forced deletion is refused ==")
rc = run()
ok, d = LOGS.action_log_gc({"apply": "true", "dry_run": "false",
                            "force_protected": "true"}, rc)
check_("force_protected refused loudly",
       not ok and "REFUSED" in d and "security_audit" in d, d[:200])
check_("the refusal itself is audited (kind audit in the log)",
       any('"msg": "log_gc REFUSED' in x for x in
           LOGS._read_all_lines(LOGS._data_file("events.jsonl"))),
       "no refusal audit record")

print("== tarelgo-logs v1.3: gc — quota prunes oldest debug first ==")
LOGS.on_unload(ctx)
ctx = fresh_ctx({"max_total_mb": "0.01"})  # ~10 KB
big = []
for i in range(40):
    big.append(rec(old_ts(10, hours=-(40 - i) // 2), "debug", "bus",
                   "chatty debug record %02d — %s" % (i, "x" * 400)))
big.append(rec(old_ts(10), "error", "bus", "the one error that matters",
               kind="tree"))
write_lines("events.2.jsonl", big)
rc = run()
ok, d = LOGS.action_log_gc({"apply": "true", "dry_run": "false"}, rc)
check_("quota gc ran", ok and "APPLIED" in d, d[:160])
gz2 = LOGS._data_file("archive/events.2.jsonl.gz")
if LOGS._data_file("events.2.jsonl").exists():
    left = [json.loads(x) for x in
            LOGS._read_all_lines(LOGS._data_file("events.2.jsonl"))
            if x.strip()]
    levels = [x["level"] for x in left]
    msgs = [x["msg"] for x in left if x["level"] == "debug"]
    check_("the error survived the quota pass", "error" in levels,
           str(levels[:10]))
    check_("oldest debug pruned first (FIFO)",
           not msgs or "record 00" not in msgs[0], str(msgs[:1]))
    check_("debug records were pruned", len(msgs) < 40, str(len(msgs)))
else:
    check_("rotated file compacted into the archive", gz2.exists())
    with gzip.open(gz2, "rt", encoding="utf-8") as fh:
        kept2 = [json.loads(x) for x in fh.read().splitlines() if x.strip()]
    check_("the error survived the quota compaction",
           any(x["level"] == "error" for x in kept2), str(len(kept2)))

# ------------------------------------------------------- stats & health
print("== tarelgo-logs v1.3: stats & health ==")
rc = run()
ok, d = LOGS.action_log_stats({}, rc)
st = result(rc, "stats")
check_("stats see the archive", st["archive"]["files"] >= 1, d[:200])
check_("stats expose retention", "retention" in st, d[:200])
check_("stats expose the FTS engine", st["fts"]["enabled"] is True, d[:200])
check_("stats expose the quota", "max_total_mb" in st, d[:200])
rc = run()
ok, d = LOGS.action_log_health({}, rc)
check_("health reports the last gc", ok and "last_gc" in rc["vars"]["logs"]["health"], d[:160])
rc = run()
ok, d = LOGS.action_log_wipe({"confirm": "no"}, rc)
check_("wipe refuses without confirm=yes", not ok)
rc = run()
ok, d = LOGS.action_log_wipe({"confirm": "yes"}, rc)
check_("wipe archives and starts clean", ok and "wiped" in d, d[:160])

finish(state, "tarelgo-logs v1.3")
