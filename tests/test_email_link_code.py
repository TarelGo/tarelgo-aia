"""Standalone tests — email-link v1.1: the one-time code HITL verdict.

No kernel required: the plugin module is loaded directly and the kernel
crypto is stubbed. Covers the fail-closed wave spec:

  - a spoofed From: with "approve 12" WITHOUT the code -> silent refusal
    + security-audit event email_verdict_rejected_no_code, no resolve;
  - the correct reply WITH the code -> verdict applied, code burned;
  - replaying the same code -> refusal (already_used) + audit event;
  - an expired code -> refusal + audit event;
  - a wrong code -> refusal (mismatch) + audit event;
  - Authentication-Results: dmarc=fail -> message blocked (no verdict,
    no watch trigger) + custom.email.auth_fail;
  - absent Authentication-Results + correct code -> verdict applied,
    journal row marked email_auth_headers_absent;
  - codes never appear in full in journals/events (masked hints only);
  - the announce mail carries the code in subject AND body and is sent
    once per approval (no re-send spam on the next cycle);
  - every emitted event name is declared in the plugin manifest (the
    kernel would refuse undeclared names).

Run:  python3 tests/test_email_link_code.py     (expect ALL GREEN)
"""
import email.mime.text  # noqa: F401  (mime machinery used to build mails)
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from fake_ctx import (FakeCtx, check, finish, load_module, manifest,  # noqa: E402
                      read_jsonl, stub_aia_crypto)

state: list = []
DATA = pathlib.Path(tempfile.mkdtemp(prefix="aia-email-link-test-"))


def check_(name, cond, detail=""):
    """check() wired to the local state list."""
    return check(name, cond, detail, state=state)


stub_aia_crypto()
os.environ.pop("TARELGO_WEBHOOK_HMAC_REQUIRED", None)

EL = load_module("email-link", "email_link_test")
ALLOWED = "boss@example.com"
CTX = FakeCtx("email-link", DATA,
              config={"smtp_host": "smtp.example.com",
                      "smtp_port": "587",
                      "smtp_mode": "starttls",
                      "announce_to": "boss@example.com",
                      "announce_enabled": "1",
                      "imap_host": "imap.example.com",
                      "allowed_senders": ALLOWED,
                      "code_ttl_hours": "48",
                      "poll_interval_s": "120"},
              secrets={"smtp_password": "pw-secret",
                       "imap_password": "imap-secret"})
EL.CTX = CTX

# capture the outgoing mail instead of touching an SMTP server
SENT_MAILS: list[tuple[str, str]] = []


def _fake_smtp(subject: str, body: str) -> tuple[bool, str]:
    SENT_MAILS.append((subject, body))
    return True, ""


EL._smtp_send = _fake_smtp


def mail_from(sender: str, subject: str, body: str,
              auth_results: str | None = "mx.example.com; dmarc=pass "
                                           "header.from=example.com") -> dict:
    """One parsed message as the poller would deliver it."""
    import email as email_mod
    from email.mime.text import MIMEText
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = "aia@example.com"
    msg["Date"] = "Fri, 19 Dec 2026 12:00:00 +0300"
    if auth_results is not None:
        msg["Authentication-Results"] = auth_results
    raw = msg.as_string().encode("utf-8")
    parsed = EL._parse_message(raw)
    return parsed


def run_cycle(messages: list[dict]):
    """Drive one full poll cycle with a canned IMAP transport."""
    class FakeCon:                       # enough for the finally: logout()
        def logout(self):
            pass
    EL._imap_connect = lambda: (FakeCon(), "")
    EL._fetch_unseen = lambda con: (messages, "")
    EL._apply_verdicts()


def codes_state() -> dict:
    return EL._codes_load()


def approval_row(aid: int) -> dict:
    return {"id": aid, "run_id": 34, "task_id": None, "agent_id": 1,
            "agent_name": "My-Aiki", "prompt": "publish the release note?",
            "created_at": "2026-12-19 12:00:00",
            "expires_at": "2026-12-21 12:00:00"}


print("== announce: one-time code in subject AND body ==")
CTX.approvals = [approval_row(12)]
SENT_MAILS.clear()
EL._announce()
check_("announce mailed one request for #12", len(SENT_MAILS) == 1,
       f"got {len(SENT_MAILS)}")
subject, body = SENT_MAILS[0] if SENT_MAILS else ("", "")
check_("subject format [TarelGo] Approve 12 - code: ...",
       subject.startswith("[TarelGo] Approve 12 - code: "), subject[:60])
code12 = subject.split("code: ", 1)[1].strip() if "code: " in subject else ""
check_("code is 8 glyphs, no I/L/O/0/1", len(code12) == 8
       and not set(code12) & set("ILO01"), code12)
check_("code present in the body too", code12 and code12 in body, body[:120])
rec = codes_state().get("12", {})
check_("code stored with TTL and hint",
       rec.get("code") == code12 and rec.get("hint", "").endswith("******"),
       str(rec.get("hint")))
check_("hint is masked (never the full code)",
       rec.get("hint") != code12, str(rec.get("hint")))

print("== announce: no re-send spam on the next cycle ==")
SENT_MAILS.clear()
EL._announce()
check_("no second mail while the code is fresh", len(SENT_MAILS) == 0,
       f"got {len(SENT_MAILS)}")

print("== forgery: From: allowlisted, verdict without code ==")
CTX.resolved.clear()
CTX.events.clear()
CTX.approvals = [approval_row(12)]
CTX.secrets["watch_json"] = ""
run_cycle([mail_from(ALLOWED, "Re: [TarelGo] Approve 12", "approve 12")])
check_("no-code forgery does NOT resolve the approval",
       len(CTX.resolved) == 0, str(CTX.resolved))
kinds = [e for e, _ in CTX.events]
check_("refusal recorded as email_verdict_rejected_no_code",
       "custom.email.verdict_rejected_no_code" in kinds, str(kinds))

print("== the correct reply with the code resolves ==")
CTX.resolved.clear()
CTX.events.clear()
run_cycle([mail_from(ALLOWED, "Re: [TarelGo] Approve 12",
                     f"approve 12 {code12}")])
check_("verdict applied once", len(CTX.resolved) == 1
       and CTX.resolved[0][0] == 12 and CTX.resolved[0][1] is True,
       str(CTX.resolved))
check_("attributed email:<sender>",
       CTX.resolved and CTX.resolved[0][2] == f"email:{ALLOWED}",
       str(CTX.resolved))
check_("code burned after success",
       (codes_state().get("12") or {}).get("used") is True
       and "code" not in (codes_state().get("12") or {}),
       str(codes_state().get("12")))

print("== replay of the same code is refused ==")
CTX.resolved.clear()
CTX.events.clear()
run_cycle([mail_from(ALLOWED, "Re: [TarelGo] Approve 12",
                     f"approve 12 {code12}")])
check_("replay does NOT resolve again", len(CTX.resolved) == 0,
       str(CTX.resolved))
kinds = [e for e, _ in CTX.events]
check_("replay refusal audited as bad code",
       "custom.email.verdict_rejected_bad_code" in kinds, str(kinds))
ev_data = dict(CTX.events[0][1]) if CTX.events else {}
check_("replay reason is already_used",
       ev_data.get("reason") == "already_used", str(ev_data))

print("== wrong code is refused ==")
CTX.resolved.clear()
CTX.events.clear()
CTX.approvals = [approval_row(13)]
SENT_MAILS.clear()
EL._announce()
subject13 = SENT_MAILS[0][0] if SENT_MAILS else ""
real13 = subject13.split("code: ", 1)[1].strip() if "code: " in subject13 else ""
forged = "".join(c if c != real13[:1] else
                 ("Z" if real13[:1] != "Z" else "Y")
                 for c in real13)
run_cycle([mail_from(ALLOWED, "", f"approve 13 {forged}")])
check_("wrong code does NOT resolve", len(CTX.resolved) == 0,
       str(CTX.resolved))
check_("wrong code audited with reason mismatch",
       CTX.events and CTX.events[-1][1].get("reason") == "mismatch",
       str(CTX.events))

print("== expired code is refused ==")
CTX.resolved.clear()
CTX.events.clear()
st = codes_state()
if "13" in st:
    st["13"]["expires"] = time.time() - 10
    EL._codes_save(st)
run_cycle([mail_from(ALLOWED, "", f"approve 13 {real13}")])
check_("expired code does NOT resolve", len(CTX.resolved) == 0,
       str(CTX.resolved))
check_("expired refusal audited",
       CTX.events and CTX.events[-1][1].get("reason") == "expired",
       str(CTX.events))

print("== dmarc=fail blocks the message completely ==")
CTX.resolved.clear()
CTX.events.clear()
CTX.tasks.clear()
CTX.secrets["watch_json"] = '{"rules": [{"name": "spy", ' \
                            '"from_contains": "insider", ' \
                            '"trigger": {"agent_id": 3}}]}'
run_cycle([mail_from("insider@example.com", "approve 12",
                     f"body approve 12 {code12} please",
                     auth_results="mx.example.com; spf=pass; dmarc=fail "
                                  "header.from=example.com")])
check_("dmarc=fail does NOT resolve", len(CTX.resolved) == 0,
       str(CTX.resolved))
check_("dmarc=fail does NOT fire watch triggers", len(CTX.tasks) == 0,
       str(CTX.tasks))
kinds = [e for e, _ in CTX.events]
check_("block audited as custom.email.auth_fail",
       "custom.email.auth_fail" in kinds, str(kinds))

print("== no Authentication-Results header: not blocked, marked ==")
CTX.resolved.clear()
CTX.events.clear()
CTX.approvals = [approval_row(14)]
SENT_MAILS.clear()
EL._announce()
subject14 = SENT_MAILS[0][0] if SENT_MAILS else ""
code14 = subject14.split("code: ", 1)[1].strip() if "code: " in subject14 else ""
run_cycle([mail_from(ALLOWED, "", f"approve 14 {code14}",
                     auth_results=None)])
check_("verdict applied without A-R header", len(CTX.resolved) == 1,
       str(CTX.resolved))
check_("no refusal events emitted", len(CTX.events) == 0, str(CTX.events))
journal = read_jsonl(CTX.data_path("inbox.jsonl"))
last = journal[-1] if journal else {}
check_("journal row carries email_auth_headers_absent",
       last.get("email_auth_headers_absent") is True, str(last.get("auth")))

print("== spf=fail from a rule-matching sender also blocks triggers ==")
CTX.tasks.clear()
CTX.events.clear()
run_cycle([mail_from("insider@example.com", "hello", "see the report",
                     auth_results="mx; arc=fail")])
check_("arc=fail does NOT fire watch triggers", len(CTX.tasks) == 0,
       str(CTX.tasks))

print("== masked code hints only, everywhere ==")
leaked = []
for event, data in CTX.events:
    if code12 and code12 in json.dumps(data):
        leaked.append(event)
    if code12 and code12 in str(data.get("code_hint", "")):
        leaked.append(event + ":hint")
for row in journal:
    if code12 and code12 in json.dumps(row):
        leaked.append("journal")
check_("no full code in any audit event or journal row", not leaked,
       str(leaked))
check_("hints are masked",
       all((d.get("code_hint") or "").endswith("******")
           for _, d in CTX.events if d.get("code_hint")),
       str([d.get("code_hint") for _, d in CTX.events]))

print("== every emitted event is declared in the manifest ==")
declared = set(manifest("email-link").get("events") or [])
check_("manifest declares the three fail-closed events",
       {"custom.email.auth_fail", "custom.email.verdict_rejected_no_code",
        "custom.email.verdict_rejected_bad_code"} <= declared,
       str(sorted(declared)))

print("== README states the security rule ==")
readme = (pathlib.Path(EL.__file__).parent / "README.md").read_text()
check_("README: 'An email without the code does not approve'",
       "An email without the code" in readme or
       "without the code does not approve" in readme)

shutil.rmtree(DATA, ignore_errors=True)
sys.exit(finish(state, "test_email_link_code"))
