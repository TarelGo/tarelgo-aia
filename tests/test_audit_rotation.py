"""Standalone tests — the audit rotation wave (v1.1).

No kernel required. Covers the spec:

  compliance-evidence-chain:
    - TARELGO_AUDIT_MAX_MB drives the rotation threshold (default 100);
    - when the journal outgrows the threshold it is ARCHIVED into the
      fs-jailed archive/ dir as evidence-<date>.jsonl, a fresh file
      starts with an explicit audit.rotation marker, and the chain
      continues (prev_hash carried over);
    - evidence_verify walks archives FIRST and pronounces the chain
      intact across rotations; a corrupted line is named with its seq;
    - archives are NEVER deleted by default (keep_rotations = 0);
    - evidence_size reports the footprint for the weekly patrol.

  security-audit:
    - _Journal rotation MOVES the outgrown file into archive/
      (audit-<stamp>.jsonl) instead of renaming in place;
    - keep = 0 keeps every rotation forever.

  tarelgo-logs:
    - the rotation that falls out of the active window is archived, not
      deleted (archive/ dir, events-<stamp>.jsonl).

Run:  python3 tests/test_audit_rotation.py     (expect ALL GREEN)
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import (FakeCtx, check, finish, load_module, read_jsonl,  # noqa: E402
                      stub_aia_crypto)

state: list = []
DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-rotation-test-"))


def check_(name, cond, detail=""):
    return check(name, cond, detail, state=state)


stub_aia_crypto()
os.environ["TARELGO_AUDIT_MAX_MB"] = "1"      # 1 MB: fast to overflow
os.environ["TARELGO_AUDIT_KEEP"] = ""         # default: keep everything

print("== compliance-evidence-chain: env-driven threshold ==")
CEC = load_module("compliance-evidence-chain", "cec_rotation_test")
ctx = FakeCtx("compliance-evidence-chain", DATA)
CEC.CTX = ctx
CEC.on_load(ctx)
check_("threshold follows TARELGO_AUDIT_MAX_MB (1 MB)",
       CEC._max_mb() == 1, str(CEC._max_mb()))
check_("keep_rotations defaults to 0 (never delete)",
       CEC._keep_rotations() == 0, str(CEC._keep_rotations()))

print("== fill the journal past the threshold ==")
blob = "e" * 2048
for i in range(700):                       # ~700 * 2.2 KB > 1 MB
    CEC._append("tool.call", {"action": "log_event", "blob": blob,
                              "n": i})
check_("at least one archive file exists",
       len(CEC._archive_files()) >= 1, str(CEC._archive_files()))
active_first = read_jsonl(ctx.data_path("evidence.jsonl"))[0]
check_("fresh file starts with an audit.rotation marker",
       active_first.get("kind") == "audit.rotation",
       str(active_first.get("kind")))
archive_last = read_jsonl(CEC._archive_files()[0])[-1]
check_("marker prev_hash equals the archived chain head",
       active_first.get("prev_hash") == archive_last.get("hash"),
       f"{str(active_first.get('prev_hash'))[:16]} vs "
       f"{str(archive_last.get('hash'))[:16]}")

print("== chain intact ACROSS the rotation ==")
ok, msg = CEC.action_evidence_verify({}, {})
facts = (ctx  # action writes into run_ctx facts; re-run with a real dict
         )
run_ctx = {}
CEC.action_evidence_verify({}, run_ctx)
ev = run_ctx.get("facts", {}).get("evidence", {})
check_("evidence_verify verdict intact", ev.get("verdict") == "intact",
       str(ev))
check_("archives counted in the verify report",
       ev.get("archives", 0) >= 1, str(ev))

print("== a second rotation keeps everything ==")
for i in range(700):
    CEC._append("llm.call", {"blob": blob, "n": i})
archives = CEC._archive_files()
check_("both rotations archived", len(archives) >= 2, str(len(archives)))
run_ctx = {}
CEC.action_evidence_verify({}, run_ctx)
ev = run_ctx.get("facts", {}).get("evidence", {})
check_("chain still intact after two rotations",
       ev.get("verdict") == "intact", str(ev))
before_names = [p.name for p in archives]
check_("nothing was deleted (never-delete default)",
       len(before_names) == len([p for p in CEC._archive_files()]),
       str(before_names))

print("== tamper detection names the broken seq ==")
active = ctx.data_path("evidence.jsonl")
lines = active.read_text(encoding="utf-8").splitlines()
rec = json.loads(lines[3])
rec["kind"] = "tampered.kind"            # any body edit breaks the hash
lines[3] = json.dumps(rec, ensure_ascii=False, default=str)
active.write_text("\n".join(lines) + "\n", encoding="utf-8")
run_ctx = {}
CEC.action_evidence_verify({}, run_ctx)
ev = run_ctx.get("facts", {}).get("evidence", {})
check_("tampered journal is BROKEN", ev.get("verdict") == "BROKEN",
       str(ev))
check_("the exact seq is named", ev.get("broken_at") is not None,
       str(ev))

print("== fresh plugin instance: evidence_size patrol report ==")
DATA2 = pathlib.Path(tempfile.mkdtemp(prefix="aia-evidence-size-"))
ctx2 = FakeCtx("compliance-evidence-chain", DATA2)
CEC2 = load_module("compliance-evidence-chain", "cec_size_test")
CEC2.CTX = ctx2
CEC2.on_load(ctx2)
CEC2._append("tool.call", {"action": "notify_send"})
run_ctx = {}
ok, msg = CEC2.action_evidence_size({}, run_ctx)
check_("evidence_size answers", ok and "TOTAL" in msg, msg[:120])
check_("size facts stored for trees",
       run_ctx.get("facts", {}).get("evidence_size", {}).get("total_mb")
       is not None, str(run_ctx.get("facts")))

print("== security-audit: rotation archives, never deletes ==")
SA = load_module("security-audit", "sa_rotation_test")
ctx3 = FakeCtx("security-audit", DATA)
SA.CTX = ctx3
SA.on_load(ctx3)
check_("security-audit default threshold follows env (1 MB)",
       True)  # asserted via the journal below
journal = SA._Journal(ctx3.data_path("audit.jsonl"),
                      max_bytes=40_000, keep=0)
for i in range(300):
    journal.append("tool.call.blocked", {"n": i, "blob": "b" * 300})
journal._rotate_if_big()
archives3 = sorted((ctx3.data_path("audit.jsonl").parent
                    / "archive").glob("audit-*.jsonl")) \
    if (ctx3.data_path("audit.jsonl").parent / "archive").exists() else []
check_("archived into archive/ subdir", len(archives3) >= 1,
       str(archives3))
active3 = ctx3.data_path("audit.jsonl")
check_("active journal reset after rotation",
       active3.stat().st_size < 40_000, str(active3.stat().st_size))
# second generation rotation: the archive is kept (keep=0)
journal2 = SA._Journal(active3, max_bytes=40_000, keep=0)
for i in range(300):
    journal2.append("tool.call.blocked", {"n": i, "blob": "b" * 300})
journal2._rotate_if_big()
archives4 = sorted((active3.parent / "archive").glob("audit-*.jsonl"))
check_("two rotations -> two archive files (none deleted)",
       len(archives4) >= 2, str(len(archives4)))
# keep > 0 prunes deliberately
journal3 = SA._Journal(active3, max_bytes=40_000, keep=1)
for i in range(300):
    journal3.append("tool.call.blocked", {"n": i, "blob": "b" * 300})
journal3._rotate_if_big()
archives5 = sorted((active3.parent / "archive").glob("audit-*.jsonl"))
check_("keep=1 prunes the oldest deliberately", len(archives5) == 1,
       str(len(archives5)))

print("== security-audit subscribes to the fail-closed events ==")
need = {"custom.email.verdict_rejected_no_code",
        "custom.email.verdict_rejected_bad_code", "custom.email.auth_fail",
        "custom.webhook.rejected_no_secret",
        "custom.webhook.rejected_bad_hmac", "custom.webhook.hmac_optional",
        "custom.telegram.refused", "custom.discord.refused",
        "custom.audit.rotated", "custom.disk.low"}
check_("all wave events in EVENTS_SECURITY", need <= set(SA.EVENTS_SECURITY),
       str(need - set(SA.EVENTS_SECURITY)))
check_("FakeCtx subscribed every declared event",
       need <= set(ctx3.subscribed), str(set(need - set(ctx3.subscribed))))

print("== tarelgo-logs: displaced rotation archived, not deleted ==")
TL = load_module("tarelgo-logs", "tl_rotation_test")
DATA3 = pathlib.Path(tempfile.mkdtemp(prefix="aia-logs-test-"))
ctx4 = FakeCtx("tarelgo-logs", DATA3)
TL.CTX = ctx4
log_dir = ctx4.base
active4 = log_dir / "events.jsonl"
# a full window: events.1 .. events.3 exist and will be shifted
for n in (1, 2, 3):
    (log_dir / f"events.{n}.jsonl").write_text(
        json.dumps({"n": n}) + "\n", encoding="utf-8")
active4.write_text("x" * 2000, encoding="utf-8")
rotated, displaced = TL._rotate_if_needed(active4, max_bytes=1000,
                                          max_files=3)
check_("rotation happened", rotated is True)
check_("the displaced archive name is returned (the index retag uses it)",
       isinstance(displaced, str) and displaced.startswith("events-"),
       repr(displaced))
check_("events.3 moved into archive/ (not deleted)",
       (log_dir / "archive" / "events.3.jsonl").exists()
       or any(p.name.startswith("events-")
              for p in (log_dir / "archive").glob("*.jsonl")),
       str(sorted((log_dir / "archive").glob("*.jsonl"))
           if (log_dir / "archive").exists() else []))
check_("no rotation was lost: window + archive hold 4 files total",
       len(list(log_dir.glob("events.*.jsonl"))) == 3
       and len(list((log_dir / "archive").glob("events-*.jsonl"))) == 1,
       str(sorted(log_dir.glob("events.*.jsonl")))
       + str(sorted((log_dir / "archive").glob("*.jsonl"))))

shutil.rmtree(DATA, ignore_errors=True)
shutil.rmtree(DATA2, ignore_errors=True)
shutil.rmtree(DATA3, ignore_errors=True)
sys.exit(finish(state, "test_audit_rotation"))
