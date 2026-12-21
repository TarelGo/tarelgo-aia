"""Standalone tests — the NULL1 security wave (security-audit 1.2 +
dlp-redaction 1.1, the pack catching up with Temple 3.1).

No kernel required. The NULL1 convention: the machine field is `sigil`,
the value is always NULL1-..., the human sees NULL1. Covers:

  security-audit 1.2:
    - every journal line carries a TOP-LEVEL `sigil` column (the NULL1
      value) lifted from data.sigil (v3.1) and data.agent_sigil (v3.0);
    - events without identity keep sigil '';
    - custom.temple.denied is declared and subscribed (refused writes
      land in the flight recorder).

  dlp-redaction 1.1:
    - a temple memory call may DECLARE its NULL1 (params.sigil) — the
      per-sigil policy keys on that declaration: a stricter mode floor
      and its own block_threshold;
    - findings/meta/event carry the `sigil` field when known;
    - a malformed declaration falls through to the global policy with a
      loud "invalid NULL1" warning (Temple refuses it anyway);
    - the global policy for everything that declares no NULL1.

Run:  python3 tests/test_null1_security_wave.py     (expect ALL GREEN)
"""
import json
import pathlib
import sys
import tempfile
import types

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import (FakeCtx, check, finish, load_module, manifest,  # noqa: E402
                      read_jsonl)


def _stub_aia_hooks():
    """A faithful stand-in for the kernel verdict helpers (aia.plugins.hooks):
    allow() / modify(payload) / block(reason) — same shapes as the kernel."""
    aia = types.ModuleType("aia")
    hooks = types.ModuleType("aia.plugins.hooks")

    def allow():
        return {"verdict": "allow"}

    def modify(payload=None):
        return {"verdict": "modify", "payload": payload or {}}

    def block(reason=""):
        return {"verdict": "block", "reason": str(reason or "")[:300]}

    hooks.allow, hooks.modify, hooks.block = allow, modify, block
    hooks.ALLOW, hooks.MODIFY, hooks.BLOCK, hooks.HALT = \
        "allow", "modify", "block", "halt"
    sys.modules.setdefault("aia", aia)
    sys.modules.setdefault("aia.plugins", types.ModuleType("aia.plugins"))
    sys.modules["aia.plugins.hooks"] = hooks


_stub_aia_hooks()

state: list = []
DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-null1-security-"))


def check_(name, cond, detail=""):
    return check(name, cond, detail, state=state)


SIG = "NULL1-K7M2Q-K7M2Q-K7M2Q-K7M2Q-K7M2Q-3"
SIG_OTHER = "NULL1-H4N5L-H4N5L-H4N5L-H4N5L-H4N5L-Q"
SECRET = "token: sk-abcdefghijklmnopqrst1234"

print("== security-audit 1.2: the sigil column ==")
spec = manifest("security-audit")
ver = str(spec["version"]).split(".")
check_("version carries the sigil family (>= 1.2)",
       (int(ver[0]), int(ver[1])) >= (1, 2))
check_("custom.logs.pruned declared (the log-deck gc audit trail)",
       "custom.logs.pruned" in (spec.get("events") or []))
check_("custom.temple.denied declared",
       "custom.temple.denied" in (spec.get("events") or []))
AUD = load_module("security-audit", "security_audit_null1_test")
actx = FakeCtx("security-audit", DATA)
AUD.on_load(actx)
check_("denied event subscribed",
       "custom.temple.denied" in actx.subscribed)


def _record(event, data):
    AUD._record({"v": 1, "event": event, "ts": "2026-12-20T00:00:00Z",
                 "data": data})


_record("custom.temple.store", {"agent_id": "worker_01", "sigil": SIG,
                                "kind": "fact", "key": "k"})
_record("custom.temple.denied", {"agent_id": "worker_01", "sigil": SIG,
                                 "reason": "NULL1 mismatch",
                                 "error": "null1_mismatch"})
_record("tool.call.blocked", {"action": "tg_post", "detail": "refused"})
lines = read_jsonl(actx.base / "audit.jsonl")
check_("journal line carries the top-level sigil (NULL1 value)",
       lines and lines[0].get("sigil") == SIG)
check_("denial line carries the sigil too",
       len(lines) > 1 and lines[1].get("sigil") == SIG)
check_("event without identity keeps sigil empty",
       lines and lines[2].get("sigil") == "")
check_("the machine field is sigil, the value is NULL1-...",
       lines and lines[0]["sigil"].startswith("NULL1-"))

# v3.0 legacy key agent_sigil is honored (mapping, not loss)
_record("custom.temple.store", {"agent_id": "old_agent",
                                "agent_sigil": SIG_OTHER})
lines = read_jsonl(actx.base / "audit.jsonl")
check_("legacy agent_sigil maps onto the sigil column",
       lines and lines[-1].get("sigil") == SIG_OTHER)

print("== dlp-redaction 1.1: per-sigil policies ==")
dspec = manifest("dlp-redaction")
check_("version bumped to 1.1.x", str(dspec["version"]).startswith("1.1"))
check_("sigil_policies config declared",
       "sigil_policies" in {c["key"] for c in
                            (dspec.get("permissions") or {}).get("config", [])})
DLP = load_module("dlp-redaction", "dlp_null1_test")
POLICIES = json.dumps({SIG: {"mode": "strict", "block_threshold": "1"}})
dctx = FakeCtx("dlp-redaction", DATA, config={"sigil_policies": POLICIES})
DLP.on_load(dctx)

# temple_put with the writer's NULL1 declaration: per-sigil STRICT floor
# applies even though the global mode is observe -> one finding blocks
payload = {"action": "temple_put",
           "params": {"kind": "note", "key": "creds", "value": SECRET,
                      "sigil": SIG},
           "meta": {"agent_id": "worker_01", "run_id": "r1"}}
verdict = DLP.before_tool_call(payload)
check_("per-sigil strict floor blocks the dump",
       verdict.get("verdict") == "block", str(verdict)[:120])
findings = [d for e, d in dctx.events if e == "custom.dlp.finding"]
check_("the finding event carries the declared sigil",
       findings and any(f.get("sigil") == SIG for f in findings))

# the same call WITHOUT the declaration: global observe -> marked only
dctx2 = FakeCtx("dlp-redaction", DATA)
DLP.CTX = dctx2
payload2 = {"action": "temple_put",
            "params": {"kind": "note", "key": "creds", "value": SECRET},
            "meta": {"agent_id": "worker_01"}}
verdict2 = DLP.before_tool_call(payload2)
check_("global observe stays hands-off without a declaration",
       verdict2.get("verdict") == "modify"
       and verdict2["payload"]["meta"]["security"]["dlp"]["action"] == "flagged")

# a DECLARED non-policy sigil: policy keys exist only for listed NULL1s
payload3 = {"action": "temple_store",
            "params": {"kind": "note", "key": "c", "value": SECRET,
                       "sigil": SIG_OTHER},
            "meta": {"agent_id": "other"}}
verdict3 = DLP.before_tool_call(payload3)
check_("a NULL1 without a policy entry falls back to the global mode",
       verdict3.get("verdict") == "modify")
check_("meta.security.dlp carries the sigil when known",
       verdict3["payload"]["meta"]["security"]["dlp"].get("sigil") == SIG_OTHER)

# malformed declaration: loud warning, global policy, no sigil attached
dctx3 = FakeCtx("dlp-redaction", DATA)
DLP.CTX = dctx3
payload4 = {"action": "temple_put",
            "params": {"kind": "note", "key": "c", "value": SECRET,
                       "sigil": "NULL1-BROKEN"},
            "meta": {"agent_id": "worker_01"}}
verdict4 = DLP.before_tool_call(payload4)
check_("malformed NULL1 declaration falls through loudly",
       verdict4.get("verdict") == "modify"
       and any("invalid NULL1" in msg for _lvl, msg in dctx3.logs),
       str(dctx3.logs[-1])[:120] if dctx3.logs else "no logs")
check_("no sigil is attached to a malformed declaration",
       "sigil" not in verdict4["payload"]["meta"]["security"]["dlp"])

# non-memory actions never see per-sigil policies
payload5 = {"action": "tg_post", "params": {"text": SECRET},
            "meta": {"agent_id": "worker_01", "sigil": SIG}}
dctx4 = FakeCtx("dlp-redaction", DATA, config={"sigil_policies": POLICIES})
DLP.CTX = dctx4
verdict5 = DLP.before_tool_call(payload5)
check_("non-memory actions stay on the global policy",
       verdict5.get("verdict") == "modify")

sys.exit(finish(state, "NULL1 SECURITY WAVE"))
