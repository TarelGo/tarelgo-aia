"""slack-adapter offline behavior tests (no kernel, no Slack).

Covers the TZ acceptance list:
  - approve 12 from Slack works (allowlisted member, HITL channel);
  - a webhook without the signing secret is refused (401);
  - a bad signature is refused (401) + audited;
  - a chat.update timeout does NOT lose the verdict (state-first discipline).
"""
import hashlib
import hmac
import json
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from conftest import PLUGIN_DIR, FakeCtx, load_module, slack_click


# --------------------------------------------------------------------- units
def test_verdict_payload_parsing(hub):
    mod, _ = hub
    assert mod.parse_verdict_payload("tarelgo:approve:12") == ("approve", "12")
    assert mod.parse_verdict_payload("tarelgo:reject:34") == ("reject", "34")
    assert mod.parse_verdict_payload("approve 12") is None
    assert mod.parse_verdict_payload("tarelgo:evil:12") is None


def test_signature_verification(hub):
    mod, _ = hub
    secret, body = "s3cret", '{"type":"block_actions"}'
    ts = str(int(time.time()))
    base = f"v0:{ts}:{body}".encode()
    good = "v0=" + hmac.new(secret.encode(), base, hashlib.sha256).hexdigest()
    ok, reason = mod.verify_slack_signature(secret, ts, body, good, 300)
    assert ok, reason
    ok, reason = mod.verify_slack_signature(secret, ts, body, "v0=deadbeef", 300)
    assert not ok and "mismatch" in reason
    # replay window
    old = str(int(time.time()) - 3600)
    ok, reason = mod.verify_slack_signature(
        secret, old, body,
        "v0=" + hmac.new(secret.encode(), f"v0:{old}:{body}".encode(),
                         hashlib.sha256).hexdigest(), 300)
    assert not ok and "replay" in reason
    # fail-closed: no secret configured -> everything refused
    ok, reason = mod.verify_slack_signature("", ts, body, good, 300)
    assert not ok and "no signing secret" in reason


def test_extract_interaction(hub):
    mod, _ = hub
    parsed = mod.extract_interaction(slack_click())
    assert parsed is not None
    kind, target, user, channel, ts = parsed
    assert (kind, target, user, channel) == ("approve", "12", "U0123ABCDEF", "C0123456789")
    assert mod.extract_interaction({"type": "block_actions"}) is None


def test_hitl_card_build(hub):
    mod, _ = hub
    text, blocks = mod.build_hitl_card({"id": 12, "prompt": "Publish?",
                                        "agent_name": "mango", "run_id": 34,
                                        "expires_at": "soon"})
    assert "#12" in text and blocks[0]["type"] == "section"
    buttons = blocks[1]["elements"]
    assert buttons[0]["value"] == "tarelgo:approve:12"
    assert buttons[1]["value"] == "tarelgo:reject:12"
    assert buttons[0]["style"] == "primary" and buttons[1]["style"] == "danger"


# ------------------------------------------------------------------ verdicts
def test_approve_from_slack_works(hub):
    """TZ: approve 12 from Slack works."""
    mod, ctx = hub
    ctx.pending_approvals.append({"id": 12, "prompt": "Publish?", "agent_name": "mango",
                                  "run_id": 34, "expires_at": "soon"})
    accepted, note = mod.process_interaction(slack_click(), source="socket")
    assert accepted, note
    # let the worker thread finish (wait for the durable resolved row)
    for _ in range(80):
        rows = mod.TARELGO.state_rows("slack-cards.jsonl")
        statuses = [r["status"] for r in rows if r["approval_id"] == 12]
        if "resolved" in statuses:
            break
        time.sleep(0.05)
    assert len(ctx.resolved) == 1
    row = ctx.resolved[0]
    assert row["id"] == 12 and row["approved"] is True
    assert row["by"] == "tarelgo:slack:U0123ABCDEF"
    # state-first discipline: resolving row exists AND resolved row exists
    rows = mod.TARELGO.state_rows("slack-cards.jsonl")
    statuses = [r["status"] for r in rows if r["approval_id"] == 12]
    assert "resolving" in statuses and "resolved" in statuses
    # the card was updated (chat.update call happened)
    assert any("chat.update" in c["url"] for c in ctx.http_calls)


def test_non_allowlisted_user_refused(hub):
    mod, ctx = hub
    accepted, note = mod.process_interaction(
        slack_click(user="U000EVIL123"), source="socket")
    assert not accepted and "user not allowed" in note
    assert ctx.resolved == []
    assert any(e[0] == "custom.tarelgo.slack.refused" for e in ctx.events)


def test_click_outside_hitl_channel_refused(hub):
    mod, ctx = hub
    accepted, note = mod.process_interaction(
        slack_click(channel="C999OTHER99"), source="webhook")
    assert not accepted and "channel not allowed" in note
    assert ctx.resolved == []


def test_update_timeout_does_not_lose_verdict(hub):
    """TZ: a chat.update timeout never loses the verdict."""
    mod, ctx = hub
    ctx.pending_approvals.append({"id": 12, "prompt": "Publish?", "agent_name": "mango",
                                  "run_id": 34, "expires_at": "soon"})
    # every chat.update fails (Slack is down); postMessage still works
    def fake_http(method, url, headers=None, body=None, timeout=None):
        ctx.http_calls.append({"method": method, "url": url, "headers": headers,
                               "body": body, "timeout": timeout})
        if "chat.update" in url:
            return {"ok": False, "status": 504, "text": "", "error": "gateway timeout"}
        return {"ok": True, "status": 200, "text": json.dumps({"ok": True, "ts": "1.2"})}
    ctx.http = fake_http
    accepted, note = mod.process_interaction(slack_click(), source="webhook")
    assert accepted, note
    for _ in range(50):
        if ctx.resolved:
            break
        time.sleep(0.05)
    # verdict applied DESPITE the dead chat.update (wait for durable rows)
    for _ in range(80):
        rows = mod.TARELGO.state_rows("slack-cards.jsonl")
        statuses = [r["status"] for r in rows if r["approval_id"] == 12]
        if "stale" in statuses:
            break
        time.sleep(0.05)
    assert ctx.resolved and ctx.resolved[0]["approved"] is True
    rows = mod.TARELGO.state_rows("slack-cards.jsonl")
    statuses = [r["status"] for r in rows if r["approval_id"] == 12]
    assert "resolved" in statuses          # verdict durable
    assert "stale" in statuses             # card marked for the reconciler
    assert any(e[0] == "custom.tarelgo.slack.card_stale" for e in ctx.events)
    # reconciler repairs the card once Slack returns
    ctx.http = FakeCtx().http              # healthy responses again
    mod.reconcile_cards()
    rows = mod.TARELGO.state_rows("slack-cards.jsonl")
    repaired = [r for r in rows if r.get("note") == "stale card repaired"]
    assert repaired and repaired[0]["approval_id"] == 12


def test_reconciler_strips_dead_buttons(hub):
    mod, ctx = hub
    mod.TARELGO.state_record("slack-cards.jsonl", {
        "approval_id": 7, "status": "announced", "channel": "C0123456789",
        "message_ts": "100.1"})
    # approval 7 is NOT pending anymore (resolved elsewhere / expired)
    ctx.pending_approvals.append({"id": 12, "prompt": "other"})
    mod.reconcile_cards()
    rows = mod.TARELGO.state_rows("slack-cards.jsonl")
    closed = [r for r in rows if r.get("status") == "closed" and r["approval_id"] == 7]
    assert closed
    assert any("chat.update" in c["url"] for c in ctx.http_calls)


# ------------------------------------------------- webhook receiver (HTTP)
class _Receiver:
    """Spin the real interactive receiver on an ephemeral localhost port."""

    def __init__(self, mod, signing_secret=None):
        mod.TARELGO.secret = (lambda key, _s=signing_secret:
                              _s if key == "slack_signing_secret" else "") \
            if signing_secret else (lambda key: "")
        self.mod = mod
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), mod._InteractiveHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def post(self, body: bytes, headers: dict):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/slack/interactive",
                                     data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode() or "{}")

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def test_receiver_no_secret_refused_401(hub):
    """TZ: a foreign webhook without the secret is refused with 401."""
    mod, ctx = hub
    receiver = _Receiver(mod, signing_secret=None)
    try:
        code, body = receiver.post(json.dumps(slack_click()).encode(),
                                   {"Content-Type": "application/json"})
        assert code == 401, (code, body)
        assert ctx.resolved == []
        assert mod.TARELGO.stats["bad_signature"] >= 1
    finally:
        receiver.close()


def test_receiver_bad_signature_401(hub):
    """TZ: a wrong signature is refused with 401 + audit."""
    mod, ctx = hub
    receiver = _Receiver(mod, signing_secret="test-signing-secret")
    try:
        code, body = receiver.post(
            json.dumps(slack_click()).encode(),
            {"Content-Type": "application/json",
             "X-Slack-Request-Timestamp": str(int(time.time())),
             "X-Slack-Signature": "v0=" + "0" * 64})
        assert code == 401, (code, body)
        assert ctx.resolved == []
        assert any(e[0] == "custom.tarelgo.slack.bad_signature" for e in ctx.events)
    finally:
        receiver.close()


def test_receiver_replayed_timestamp_403(hub):
    mod, ctx = hub
    receiver = _Receiver(mod, signing_secret="test-signing-secret")
    try:
        body = json.dumps(slack_click()).encode()
        old = str(int(time.time()) - 9999)
        base = f"v0:{old}:{body.decode()}".encode()
        sig = "v0=" + hmac.new(b"test-signing-secret", base, hashlib.sha256).hexdigest()
        code, _ = receiver.post(body, {"Content-Type": "application/json",
                                       "X-Slack-Request-Timestamp": old,
                                       "X-Slack-Signature": sig})
        assert code == 403
        assert ctx.resolved == []
    finally:
        receiver.close()


def test_receiver_valid_signature_accepts_click(hub):
    mod, ctx = hub
    ctx.pending_approvals.append({"id": 12, "prompt": "Publish?", "agent_name": "mango",
                                  "run_id": 34, "expires_at": "soon"})
    receiver = _Receiver(mod, signing_secret="test-signing-secret")
    try:
        body = json.dumps(slack_click(value="tarelgo:approve:12")).encode()
        ts = str(int(time.time()))
        base = f"v0:{ts}:{body.decode()}".encode()
        sig = "v0=" + hmac.new(b"test-signing-secret", base, hashlib.sha256).hexdigest()
        code, payload = receiver.post(body, {"Content-Type": "application/json",
                                             "X-Slack-Request-Timestamp": ts,
                                             "X-Slack-Signature": sig})
        assert code == 200 and payload.get("ok") is True
        for _ in range(50):
            if ctx.resolved:
                break
            time.sleep(0.05)
        assert ctx.resolved and ctx.resolved[0]["by"] == "tarelgo:slack:U0123ABCDEF"
    finally:
        receiver.close()


def test_receiver_url_verification_echo(hub):
    mod, _ = hub
    receiver = _Receiver(mod, signing_secret="test-signing-secret")
    try:
        body = json.dumps({"type": "url_verification",
                           "challenge": "ch_abc123"}).encode()
        ts = str(int(time.time()))
        base = f"v0:{ts}:{body.decode()}".encode()
        sig = "v0=" + hmac.new(b"test-signing-secret", base, hashlib.sha256).hexdigest()
        code, payload = receiver.post(body, {"Content-Type": "application/json",
                                             "X-Slack-Request-Timestamp": ts,
                                             "X-Slack-Signature": sig})
        assert code == 200 and payload.get("challenge") == "ch_abc123"
    finally:
        receiver.close()


# ------------------------------------------------------------- actions/manifest
def test_actions_contract(hub):
    mod, ctx = hub
    ok, detail = mod.action_send({"text": "hello {text}"}, {"llm_output": "world"})
    assert ok and "sent to C0123456789" in detail
    ok, detail = mod.action_hitl({"prompt": "Deploy?", "ttl_hours": 6}, {})
    assert ok and "#42" in detail
    ok, detail = mod.action_chat_read({"channel_id": "C0555AAA333", "count": 5}, {})
    assert ok  # fake http answers conversations.history as ok
    run_vars = {}
    mod.action_chat_read({"channel_id": "C0555AAA333"}, run_vars)
    assert "slack" in run_vars.get("vars", {})
    ok, detail = mod.action_chat_read({"channel_id": "C000NOTLISTED"}, {})
    assert not ok and "read_channel_ids" in detail


def test_manifest_contract():
    import yaml
    spec = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text())
    assert spec["entry"] == "main.py"
    assert spec["api"] == ">=2.0"
    actions = [a["name"] for a in spec["actions"]]
    assert actions == ["slack_send", "slack_hitl", "slack_chat_read"]
    events = spec["events"]
    for needed in ("custom.tarelgo.slack.refused", "custom.tarelgo.slack.bad_signature",
                   "custom.tarelgo.slack.card_stale"):
        assert needed in events
    assert "api.slack.com" in spec["permissions"]["network"]
    assert "hooks.slack.com" in spec["permissions"]["network"]
    assert spec["permissions"]["approvals"] is True
    # every config key carries a user-friendly tooltip
    for cfg in spec["permissions"]["config"]:
        assert cfg.get("tip"), f"config '{cfg['key']}' has no tooltip"
