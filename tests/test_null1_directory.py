"""Standalone tests — NULL1 Directory (sigil-directory v1.0).

No kernel required. The NULL1 convention: the machine field is `sigil`,
the value is always NULL1-..., the human sees NULL1. Covers:

  - the manifest: name matches the folder, events are declared, actions
    are unique and match the kernel regex;
  - the identity event (custom.temple.sigil) creates the catalog row:
    sigil <-> agent_id <-> class, idempotent;
  - store/import/denied signals count on the sigil row (stores / imports
    / denials) and refresh last_seen; a denial with no sigil counts on
    the agent's row when known;
  - sigil_dir_show answers by NULL1 and by agent_id; an unknown NULL1
    refuses with a NULL1-led message;
  - sigil_dir_list filters by class and search, sorted by last_seen;
  - sigil_dir_forget hides a row (double confirmation required);
  - sigil_dir_export writes a JSON snapshot (key sigil, value NULL1-...);
  - the catalog is bounded (max_entries eviction) and the observer never
    raises on garbage.

Run:  python3 tests/test_null1_directory.py     (expect ALL GREEN)
"""
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import FakeCtx, check, finish, load_module, manifest  # noqa: E402

state: list = []
DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-null1-directory-"))


def check_(name, cond, detail=""):
    return check(name, cond, detail, state=state)


SIG_A = "NULL1-K7M2Q-K7M2Q-K7M2Q-K7M2Q-K7M2Q-3"   # синтетический, но валидный
SIG_B = "NULL1-H4N5L-H4N5L-H4N5L-H4N5L-H4N5L-Q"


def envelope(event, data):
    return {"v": 1, "event": event, "ts": "2026-12-20T00:00:00Z",
            "data": data}


def _row(mod, sigil):
    ok, d = mod.action_sigil_dir_show({"sigil": sigil}, {})
    return json.loads(d) if ok else None


print("== sigil-directory: manifest ==")
spec = manifest("sigil-directory")
check_("name matches the folder", spec["name"] == "sigil-directory")
check_("fail-open observer", spec["on_failure"] == "fail-open")
check_("ships disabled", spec["default_on"] is False)
check_("no network permission",
       not (spec.get("permissions") or {}).get("network"))
declared = set(spec.get("events") or [])
check_("temple identity event declared",
       "custom.temple.sigil" in declared)
check_("denied signal declared", "custom.temple.denied" in declared)
names = [a["name"] for a in spec["actions"]]
import re
check_("action names match the kernel regex",
       all(re.match(r"^[a-z][a-z0-9_]{1,39}$", n) for n in names))
check_("actions unique", len(names) == len(set(names)))
check_("NULL1 in the human-facing description",
       "NULL1" in (spec.get("description") or ""))

print("== sigil-directory: passive catalog ==")
DIR = load_module("sigil-directory", "sigil_directory_test")
ctx = FakeCtx("sigil-directory", DATA, config={"max_entries": "10"})
DIR.on_load(ctx)
check_("subscribed to declared events only",
       set(ctx.subscribed) == declared, str(ctx.subscribed))

DIR._observe(envelope("custom.temple.sigil",
                      {"agent_id": "worker_01", "sigil": SIG_A,
                       "class": "HNT"}))
row = _row(DIR, SIG_A)
check_("identity event creates the row",
       row and row["agent_id"] == "worker_01" and row["class"] == "HNT")
check_("the machine field is sigil, the value is NULL1",
       row and row["sigil"] == SIG_A)

DIR._observe(envelope("custom.temple.store",
                      {"agent_id": "worker_01", "sigil": SIG_A,
                       "kind": "fact", "key": "k"}))
row = _row(DIR, SIG_A)
check_("store signal counts on the NULL1 row", row and row["stores"] == 1)

DIR._observe(envelope("custom.temple.denied",
                      {"agent_id": "worker_01", "sigil": SIG_A,
                       "reason": "NULL1 mismatch", "error": "null1_mismatch"}))
row = _row(DIR, SIG_A)
check_("denial signal counts", row and row["denials"] == 1)

DIR._observe(envelope("custom.temple.import",
                      {"agent_id": "worker_01", "sigil": SIG_A, "count": 5}))
row = _row(DIR, SIG_A)
check_("import signal counts", row and row["imports"] == 1)

# идемпотентность апсерта идентичности
DIR._observe(envelope("custom.temple.sigil",
                      {"agent_id": "worker_01", "sigil": SIG_A,
                       "class": "HNT"}))
check_("identity upsert is idempotent",
       len(DIR._q("SELECT * FROM catalog", (), "all")) == 1)

# отказ без сигила — на строке агента, когда каталог её знает
DIR._observe(envelope("custom.temple.denied",
                      {"agent_id": "worker_01", "reason": "cross-agent lock"}))
row = _row(DIR, SIG_A)
check_("pre-sigil denial lands on the agent's row",
       row and row["denials"] == 2)

print("== sigil-directory: actions ==")
ok, d = DIR.action_sigil_dir_show({"agent_id": "worker_01"}, {})
check_("show by agent_id", ok and json.loads(d)["sigil"] == SIG_A)
ok, d = DIR.action_sigil_dir_show({"sigil": SIG_B}, {})
check_("unknown NULL1 refuses NULL1-led",
       not ok and d.startswith("unknown NULL1:"), d[:80])
DIR._observe(envelope("custom.temple.sigil",
                      {"agent_id": "scout_02", "sigil": SIG_B,
                       "class": "PRM"}))
ok, d = DIR.action_sigil_dir_list({"class": "PRM"}, {})
body = json.loads(d)
check_("list filters by class",
       ok and body["count"] == 1 and body["entries"][0]["sigil"] == SIG_B)
ok, d = DIR.action_sigil_dir_list({"q": "worker"}, {})
check_("list searches by agent_id",
       ok and json.loads(d)["count"] == 1)
ok, d = DIR.action_sigil_dir_forget({"sigil": SIG_B}, {})
check_("forget without confirm is refused",
       not ok and "confirm" in d)
ok, d = DIR.action_sigil_dir_forget({"sigil": SIG_B, "confirm": "FORGET"}, {})
check_("forget with confirm hides the row", ok)
ok, d = DIR.action_sigil_dir_list({}, {})
check_("hidden row leaves the list", json.loads(d)["count"] == 1)
ok, d = DIR.action_sigil_dir_export({}, {})
check_("export writes a snapshot", ok and "выгружено" in d)
ok, d = DIR.action_sigil_dir_stats({}, {})
st = json.loads(d)
check_("stats counts entities and signals",
       ok and st["entities"] == 1 and st["stores"] == 1 and st["denials"] == 2)

print("== sigil-directory: bounded + never raises ==")
for i in range(20):
    DIR._observe(envelope("custom.temple.sigil",
                          {"agent_id": "agent_%d" % i,
                           "sigil": "NULL1-%05d-%05d-%05d-%05d-%05d-0"
                                    % (i, i, i, i, i), "class": "EXT"}))
total = DIR._q("SELECT COUNT(*) c FROM catalog", (), "one")["c"]
check_("catalog bounded by max_entries", total <= 10 + 2,
       "rows=%d" % total)
try:
    DIR._observe({"event": "custom.temple.store", "data": None})
    DIR._observe({"event": "unknown.event", "data": {"sigil": "X"}})
    DIR._observe({"garbage": True})
    never_raised = True
except Exception:
    never_raised = False
check_("observer never raises on garbage", never_raised)

sys.exit(finish(state, "NULL1 DIRECTORY"))
