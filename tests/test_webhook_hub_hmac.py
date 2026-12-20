"""Standalone tests — webhook-hub v1.1: fail-closed HMAC by default.

No kernel required: the plugin module is loaded directly, hooks_json is
a plain secret, deliveries are synthetic events. Covers the spec:

  - verify_hmac defaults to REQUIRED in plugin.yaml and stays required
    when TARELGO_WEBHOOK_HMAC_REQUIRED is unset/true;
  - mode=task hook WITHOUT a secret -> refused (ValueError, the kernel
    door answers its standard non-2xx), NOTHING submitted, audit event
    webhook_rejected_no_secret;
  - wrong signature -> refused + audit webhook_rejected_bad_hmac;
  - valid signature -> accepted, task submitted;
  - verify_hmac: optional (explicit per-hook decision) without a secret
    -> accepted + loud audit warning at every startup;
  - optional hook WITH a secret -> signature still enforced;
  - TARELGO_WEBHOOK_HMAC_REQUIRED=false -> optional by default, with the
    loud startup warning;
  - every emitted event name is declared in the manifest.

Run:  python3 tests/test_webhook_hub_hmac.py     (expect ALL GREEN)
"""
import hashlib
import hmac
import json
import os
import pathlib
import shutil
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import (FakeCtx, check, finish, load_module, manifest,  # noqa: E402
                      read_jsonl)

state: list = []
DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-webhook-hub-test-"))


def check_(name, cond, detail=""):
    return check(name, cond, detail, state=state)


SECRET = "whsec-test-0123456789abcdef"
BODY = '{"alert": "ci-failed", "repo": "tarelgo-aia"}'


def signed_body(body: str, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body.encode(),
                                hashlib.sha256).hexdigest()


def event(hook_id: str, body: str, sig: str | None = None,
          mode_hint: str = "task") -> dict:
    headers = {}
    if sig is not None:
        headers["x-hub-signature-256"] = sig
    return {"plugin": "webhook-hub", "ip": "203.0.113.7",
            "headers": headers, "query": {"hook": hook_id},
            "json": json.loads(body) if body.strip().startswith("{") else None,
            "raw_text": body}


def hooks_json(cfg: dict) -> dict:
    return {"hooks_json": json.dumps(cfg)}


def fresh_ctx(cfg: dict) -> FakeCtx:
    ctx = FakeCtx("webhook-hub", DATA, secrets=hooks_json(cfg))
    return ctx


os.environ.pop("TARELGO_WEBHOOK_HMAC_REQUIRED", None)
WH = load_module("webhook-hub", "webhook_hub_test")

print("== manifest: verify_hmac defaults to required ==")
spec = manifest("webhook-hub")
cfg_decl = {c["key"]: c for c in (spec.get("permissions") or {})
            .get("config", [])}
check_("plugin.yaml declares verify_hmac", "verify_hmac" in cfg_decl)
check_("default is 'required'",
       (cfg_decl.get("verify_hmac") or {}).get("default") == "required",
       str(cfg_decl.get("verify_hmac")))
check_("manifest declares the three audit events",
       {"custom.webhook.rejected_no_secret", "custom.webhook.rejected_bad_hmac",
        "custom.webhook.hmac_optional"} <= set(spec.get("events") or []),
       str(spec.get("events")))

print("== startup: no optional hooks -> no warning, policy required ==")
ctx = fresh_ctx({"deploy": {"mode": "task", "agent_id": 3,
                            "task_name": "Webhook deploy",
                            "secret": SECRET,
                            "tree": {"act": "log_event", "params": {}}}})
WH.on_load(ctx)
check_("policy resolved to required", WH._hmac_default == "required",
       WH._hmac_default)
check_("no optional-mode warning emitted", len(ctx.events) == 0,
       str(ctx.events))

print("== mode=task WITH secret and valid signature -> accepted ==")
WH.on_ingest(ctx, event("deploy", BODY, signed_body(BODY, SECRET)))
check_("task submitted once", len(ctx.tasks) == 1, str(ctx.tasks))
check_("journal says task submitted",
       any("task submitted" in (r.get("note") or "")
           for r in read_jsonl(ctx.data_path("ingested.jsonl"))))

print("== mode=task WITHOUT secret (required) -> refused + audit ==")
ctx2 = fresh_ctx({"deploy": {"mode": "task", "agent_id": 3,
                             "task_name": "Webhook deploy",
                             "tree": {"act": "log_event", "params": {}}}})
WH.on_load(ctx2)
refused = False
try:
    WH.on_ingest(ctx2, event("deploy", BODY, None))
except ValueError as exc:
    refused = True
    check_("refusal mentions the missing HMAC secret",
           "secret" in str(exc).lower(), str(exc))
check_("delivery refused (ValueError to the door)", refused)
check_("NOTHING submitted", len(ctx2.tasks) == 0, str(ctx2.tasks))
kinds = [e for e, _ in ctx2.events]
check_("audited as webhook_rejected_no_secret",
       "custom.webhook.rejected_no_secret" in kinds, str(kinds))

print("== wrong signature -> refused + audit ==")
ctx3 = fresh_ctx({"deploy": {"mode": "task", "agent_id": 3,
                             "secret": SECRET,
                             "tree": {"act": "log_event", "params": {}}}})
WH.on_load(ctx3)
refused = False
try:
    WH.on_ingest(ctx3, event("deploy", BODY,
                             signed_body(BODY, "wrong-secret")))
except ValueError:
    refused = True
check_("bad HMAC refused", refused)
check_("NOTHING submitted on bad signature", len(ctx3.tasks) == 0,
       str(ctx3.tasks))
kinds = [e for e, _ in ctx3.events]
check_("audited as webhook_rejected_bad_hmac",
       "custom.webhook.rejected_bad_hmac" in kinds, str(kinds))

print("== missing signature header (required) -> refused + audit ==")
ctx4 = fresh_ctx({"deploy": {"mode": "task", "agent_id": 3,
                             "secret": SECRET,
                             "tree": {"act": "log_event", "params": {}}}})
WH.on_load(ctx4)
refused = False
try:
    WH.on_ingest(ctx4, event("deploy", BODY, None))
except ValueError:
    refused = True
check_("missing signature refused", refused)
kinds = [e for e, _ in ctx4.events]
check_("missing signature audited as bad_hmac",
       "custom.webhook.rejected_bad_hmac" in kinds, str(kinds))

print("== verify_hmac: optional, no secret -> accepted + loud warning ==")
ctx5 = fresh_ctx({"ci": {"mode": "log", "verify_hmac": "optional"}})
WH.on_load(ctx5)
kinds = [e for e, _ in ctx5.events]
check_("startup warning custom.webhook.hmac_optional emitted",
       "custom.webhook.hmac_optional" in kinds, str(kinds))
warn_data = dict(ctx5.events[0][1]) if ctx5.events else {}
check_("warning names the hook", warn_data.get("hooks") == ["ci"],
       str(warn_data))
# policy stays required for the OTHER hook-less hook definitions
WH.on_ingest(ctx5, event("ci", BODY, None))
check_("unsigned delivery accepted under optional",
       any("unsigned" in (r.get("note") or "")
           for r in read_jsonl(ctx5.data_path("ingested.jsonl"))))

print("== optional hook WITH a secret still enforces the signature ==")
ctx6 = fresh_ctx({"ci": {"mode": "log", "verify_hmac": "optional",
                         "secret": SECRET}})
WH.on_load(ctx6)
refused = False
try:
    WH.on_ingest(ctx6, event("ci", BODY, None))
except ValueError:
    refused = True
check_("optional + secret set + no signature -> refused", refused)
check_("refusal audited (bad_hmac)",
       any(e == "custom.webhook.rejected_bad_hmac" for e, _ in ctx6.events),
       str(ctx6.events))
WH.on_ingest(ctx6, event("ci", BODY, signed_body(BODY, SECRET)))
check_("optional + secret + valid signature -> accepted",
       any("logged" in (r.get("note") or "")
           for r in read_jsonl(ctx6.data_path("ingested.jsonl"))))

print("== env TARELGO_WEBHOOK_HMAC_REQUIRED=false -> optional default ==")
ctx7 = fresh_ctx({"ci": {"mode": "log"}})
os.environ["TARELGO_WEBHOOK_HMAC_REQUIRED"] = "false"
WH.on_load(ctx7)
os.environ.pop("TARELGO_WEBHOOK_HMAC_REQUIRED", None)
check_("env opt-out resolves policy to optional",
       WH._hmac_default == "optional", WH._hmac_default)
check_("opt-out warned in the audit journal", len(ctx7.events) == 1,
       str(ctx7.events))
os.environ["TARELGO_WEBHOOK_HMAC_REQUIRED"] = "true"
ctx8 = fresh_ctx({"ci": {"mode": "log"}})
WH.on_load(ctx8)
os.environ.pop("TARELGO_WEBHOOK_HMAC_REQUIRED", None)
check_("env true keeps policy required", WH._hmac_default == "required",
       WH._hmac_default)
check_("no warning under required", len(ctx8.events) == 0, str(ctx8.events))

print("== config verify_hmac wins over env ==")
ctx9 = FakeCtx("webhook-hub", DATA,
               config={"verify_hmac": "required"},
               secrets=hooks_json({"ci": {"mode": "log"}}))
os.environ["TARELGO_WEBHOOK_HMAC_REQUIRED"] = "false"
WH.on_load(ctx9)
os.environ.pop("TARELGO_WEBHOOK_HMAC_REQUIRED", None)
check_("explicit config beats env", WH._hmac_default == "required",
       WH._hmac_default)

print("== log-mode hook without secret (required) is refused too ==")
ctx10 = fresh_ctx({"plainlog": {"mode": "log"}})
WH.on_load(ctx10)
refused = False
try:
    WH.on_ingest(ctx10, event("plainlog", BODY, None))
except ValueError:
    refused = True
check_("log hook without secret refused", refused)
check_("refusal audited (no_secret)",
       any(e == "custom.webhook.rejected_no_secret" for e, _ in ctx10.events),
       str(ctx10.events))

shutil.rmtree(DATA, ignore_errors=True)
sys.exit(finish(state, "test_webhook_hub_hmac"))
