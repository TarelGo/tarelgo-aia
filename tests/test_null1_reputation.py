"""Standalone tests — NULL1 Reputation (sigil-reputation v1.0).

No kernel required. The NULL1 convention: the machine field is `sigil`,
the value is always NULL1-..., the human sees NULL1. Covers:

  - the manifest: name matches the folder, GOOD/BAD events declared,
    actions unique and match the kernel regex, fail-open, no network;
  - identity upsert from custom.temple.sigil (idempotent);
  - GOOD signals (store/export) build credit; BAD signals (quarantine /
    leak / denied) build debt with the reason kept;
  - verdicts: watch after watch_after_bad, flagged after flag_after_bad,
    trusted after trust_after_good clean goods — recomputed per signal;
  - sigil_rep_decay halves counters and re-evaluates verdicts;
  - sigil_rep_top / sigil_rep_flagged / sigil_rep_stats are honest;
  - an unknown NULL1 refuses with a NULL1-led message; a signal with no
    identity lands on the agent's row when the ledger knows it;
  - the ledger is bounded and the observer never raises on garbage.

Run:  python3 tests/test_null1_reputation.py     (expect ALL GREEN)
"""
import json
import pathlib
import re
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import FakeCtx, check, finish, load_module, manifest  # noqa: E402

state: list = []
DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-null1-reputation-"))

CFG = {"watch_after_bad": "1", "flag_after_bad": "3",
       "trust_after_good": "10", "max_entries": "50"}


def check_(name, cond, detail=""):
    return check(name, cond, detail, state=state)


def envelope(event, data):
    return {"v": 1, "event": event, "ts": "2026-12-20T00:00:00Z",
            "data": data}


SIG_A = "NULL1-K7M2Q-K7M2Q-K7M2Q-K7M2Q-K7M2Q-3"   # рабочая лошадка
SIG_B = "NULL1-H4N5L-H4N5L-H4N5L-H4N5L-H4N5L-Q"   # нарушитель


def _row(mod, sigil):
    ok, d = mod.action_sigil_rep_show({"sigil": sigil}, {})
    return json.loads(d) if ok else None


print("== sigil-reputation: manifest ==")
spec = manifest("sigil-reputation")
check_("name matches the folder", spec["name"] == "sigil-reputation")
check_("fail-open observer", spec["on_failure"] == "fail-open")
check_("ships disabled", spec["default_on"] is False)
check_("no network permission",
       not (spec.get("permissions") or {}).get("network"))
declared = set(spec.get("events") or [])
check_("good signals declared",
       {"custom.temple.store", "custom.temple.export"} <= declared)
check_("bad signals declared",
       {"custom.temple.quarantine", "custom.temple.leak",
        "custom.temple.denied"} <= declared)
names = [a["name"] for a in spec["actions"]]
check_("action names match the kernel regex",
       all(re.match(r"^[a-z][a-z0-9_]{1,39}$", n) for n in names))
check_("actions unique", len(names) == len(set(names)))
check_("NULL1 in the human-facing description",
       "NULL1" in (spec.get("description") or ""))

print("== sigil-reputation: ledger ==")
REP = load_module("sigil-reputation", "sigil_reputation_test")
ctx = FakeCtx("sigil-reputation", DATA, config=dict(CFG))
REP.on_load(ctx)
check_("subscribed to declared events only",
       set(ctx.subscribed) == declared, str(ctx.subscribed))

REP._observe(envelope("custom.temple.sigil",
                      {"agent_id": "worker_01", "sigil": SIG_A,
                       "class": "HNT"}))
row = _row(REP, SIG_A)
check_("identity creates the row (clean)",
       row and row["agent_id"] == "worker_01" and row["verdict"] == "clean")

for _ in range(10):
    REP._observe(envelope("custom.temple.store",
                          {"agent_id": "worker_01", "sigil": SIG_A}))
row = _row(REP, SIG_A)
check_("good signals build credit", row and row["good"] == 10)
check_("trusted verdict after 10 clean goods",
       row and row["verdict"] == "trusted")

REP._observe(envelope("custom.temple.denied",
                      {"agent_id": "worker_01", "sigil": SIG_A,
                       "reason": "NULL1 mismatch",
                       "error": "null1_mismatch"}))
row = _row(REP, SIG_A)
check_("bad signal drops the verdict to watch",
       row and row["bad"] == 1 and row["verdict"] == "watch")
check_("the refusal reason is kept",
       row and "NULL1 mismatch" in row["last_bad_reason"])

for _ in range(2):
    REP._observe(envelope("custom.temple.quarantine",
                          {"agent_id": "worker_01", "sigil": SIG_A,
                           "reason": "checksum mismatch"}))
row = _row(REP, SIG_A)
check_("flagged verdict at the threshold",
       row and row["bad"] == 3 and row["verdict"] == "flagged")

print("== sigil-reputation: decay + reports ==")
ok, d = REP.action_sigil_rep_decay({"factor": "0.5"}, {})
body = json.loads(d)
row = _row(REP, SIG_A)
check_("decay halves counters", row and row["good"] == 5 and row["bad"] == 1)
check_("decay re-evaluates the verdict",
       row and row["verdict"] == "watch")

REP._observe(envelope("custom.temple.sigil",
                      {"agent_id": "scout_02", "sigil": SIG_B,
                       "class": "PRM"}))
for _ in range(15):
    REP._observe(envelope("custom.temple.export",
                          {"agent_id": "scout_02", "sigil": SIG_B}))
ok, d = REP.action_sigil_rep_top({"limit": "5"}, {})
top = json.loads(d)
check_("top lists clean/trusted by good",
       ok and top["entries"] and top["entries"][0]["sigil"] == SIG_B)
ok, d = REP.action_sigil_rep_flagged({"limit": "5"}, {})
flagged = json.loads(d)
check_("flagged lists the offender",
       ok and flagged["count"] == 1
       and flagged["entries"][0]["sigil"] == SIG_A)
ok, d = REP.action_sigil_rep_stats({}, {})
st = json.loads(d)
check_("stats are honest", ok and st["total"] == 2
       and st["good_signals"] == 20 and st["bad_signals"] == 1
       and st["thresholds"]["flag_after_bad"] == 3,
       json.dumps(st, ensure_ascii=False)[:160])

print("== sigil-reputation: edges ==")
ok, d = REP.action_sigil_rep_show({"sigil": "NULL1-NOPE-NOPE-NOPE-NOPE-NOPE-0"}, {})
check_("unknown NULL1 refuses NULL1-led",
       not ok and d.startswith("unknown NULL1:"), d[:80])
# сигнал без sigil, но с известным agent_id — на строку агента
REP._observe(envelope("custom.temple.leak", {"agent_id": "scout_02",
                                             "reason": "own credential"}))
row = _row(REP, SIG_B)
check_("sigil-less bad signal lands on the agent's row",
       row and row["bad"] == 1 and "credential" in row["last_bad_reason"])
# предел реестра: 60 тихих идентичностей при cap=50
for i in range(60):
    REP._observe(envelope("custom.temple.sigil",
                          {"agent_id": "filler_%d" % i,
                           "sigil": "FILLER-%d" % i, "class": "EXT"}))
total = REP._q("SELECT COUNT(*) c FROM ledger", (), "one")["c"]
check_("ledger bounded by max_entries", total <= 52, "rows=%d" % total)
try:
    REP._observe({"event": "custom.temple.store", "data": None})
    REP._observe({"event": "custom.temple.leak"})
    REP._observe({"garbage": True})
    never_raised = True
except Exception:
    never_raised = False
check_("observer never raises on garbage", never_raised)

sys.exit(finish(state, "NULL1 REPUTATION"))
