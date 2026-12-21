"""Offline tests for the whatsapp-adapter (webhook security + builders + HITL)."""
import hashlib
import hmac
import json

import pytest


# ---------------------------------------------------------------------------
# Webhook verification (bridge + ingest)
# ---------------------------------------------------------------------------
def test_challenge_verification(wa):
    ok, challenge = wa.verify_challenge(
        {"hub.mode": "subscribe", "hub.verify_token": "tok", "hub.challenge": "CH123"}, "tok")
    assert ok and challenge == "CH123"
    ok, _ = wa.verify_challenge(
        {"hub.mode": "subscribe", "hub.verify_token": "WRONG", "hub.challenge": "CH123"}, "tok")
    assert not ok
    ok, _ = wa.verify_challenge({"hub.mode": "denied", "hub.verify_token": "tok",
                                 "hub.challenge": "CH123"}, "tok")
    assert not ok


def test_meta_signature_check(wa):
    raw = json.dumps({"entry": []})
    secret = "appsecret"
    good = "sha256=" + hmac.new(secret.encode(), raw.encode(), hashlib.sha256).hexdigest()
    assert wa.verify_signature(raw, good, secret)[0] is True
    assert wa.verify_signature(raw, "sha256=" + "0" * 64, secret)[0] is False
    ok, note = wa.verify_signature(raw, "", "")
    assert ok and "disabled" in note  # spec: signature validation applies "when enabled"


def test_ingest_signature_fail_closed(wa, ctx):
    wa.TARELGO.bind(ctx)
    ctx._secrets["waba_app_secret"] = "s"
    raw = json.dumps({"entry": []})
    with pytest.raises(PermissionError):
        wa.on_ingest(ctx, {"raw_text": raw,
                           "headers": {"x-hub-signature-256": "sha256=" + "0" * 64},
                           "json": {}})
    assert any("rejected" in rec["event"] for rec in ctx.audit_lines())


# ---------------------------------------------------------------------------
# Payload builders and spec limits
# ---------------------------------------------------------------------------
def test_buttons_max_three(wa):
    buttons = [{"id": f"b{i}", "title": f"Btn {i}"} for i in range(3)]
    payload, err = wa.build_buttons_payload("79001234567", "Pick", buttons)
    assert err is None and len(payload["interactive"]["action"]["buttons"]) == 3
    payload, err = wa.build_buttons_payload("79001234567", "Pick", buttons + [{"id": "b4", "title": "Four"}])
    assert payload is None and "3 buttons" in err


def test_button_title_clamped_to_20(wa):
    payload, err = wa.build_buttons_payload("79001234567", "Pick",
                                            [{"id": "x", "title": "T" * 40}])
    assert err is None
    assert len(payload["interactive"]["action"]["buttons"][0]["reply"]["title"]) == 20


def test_list_rows_total_limit_10(wa):
    listing = {"button": "Menu",
               "sections": [{"title": "S", "rows": [{"id": f"r{i}", "title": f"Row {i}"} for i in range(12)]}]}
    payload, err = wa.build_list_payload("79001234567", "Pick", listing)
    assert payload is None and "rows total" in err
    listing["sections"] = [{"title": "S",
                            "rows": [{"id": f"r{i}", "title": f"Row {i}"} for i in range(10)]}]
    payload, err = wa.build_list_payload("79001234567", "Pick", listing)
    assert err is None
    rows = payload["interactive"]["action"]["sections"][0]["rows"]
    assert len(rows) == 10


def test_text_limit_4096(wa):
    payload, err = wa.build_text_payload("79001234567", "x" * 5000)
    assert err is None and len(payload["text"]["body"]) == 4096


def test_template_payload_required_fields(wa):
    payload, err = wa.build_template_payload("79001234567", {"name": "hello_world", "language": "ru"})
    assert err is None and payload["template"]["language"]["code"] == "ru"
    payload, err = wa.build_template_payload("79001234567", {})
    assert payload is None and "template.name" in err


# ---------------------------------------------------------------------------
# message.send path: URL/auth/audit/observability
# ---------------------------------------------------------------------------
def test_send_action_calls_cloud_api(wa, ctx):
    wa.TARELGO.bind(ctx)
    ctx._secrets["waba_access_token"] = "tok"
    ctx._cfg["waba_number_id"] = "12345"
    ctx._cfg["waba_api_version"] = "v21.0"
    ok, detail = wa.action_send({"to": "+79001234567", "text": "hi"}, {})
    assert ok and "wamid.test" in detail
    call = ctx.http_calls[-1]
    assert call["url"].startswith("https://graph.facebook.com/v21.0/12345/messages")
    assert call["headers"]["Authorization"] == "Bearer tok"
    body = json.loads(call["body"])
    assert body["messaging_product"] == "whatsapp" and body["text"]["body"] == "hi"
    events = [rec["event"] for rec in ctx.audit_lines()]
    assert "message.send" in events
    sent = [rec for rec in ctx.audit_lines() if rec["event"] == "message.send"][0]
    assert sent["message_id"] == "wamid.test" and sent["status"] == "ok"
    assert "latency_ms" in sent
    assert any(n.endswith("message_sent") for n, _ in ctx.events)


def test_send_without_secret_fails_clean(wa, ctx):
    wa.TARELGO.bind(ctx)
    ok, detail = wa.action_send({"to": "79001234567", "text": "hi"}, {})
    assert not ok and "waba_access_token" in detail
    assert ctx.http_calls == []


def test_429_5xx_exponential_backoff(wa, ctx, monkeypatch):
    sleeps = []
    monkeypatch.setattr(wa.time, "sleep", lambda s: sleeps.append(s))
    wa.TARELGO.bind(ctx)
    ctx._secrets["waba_access_token"] = "tok"
    ctx._cfg["waba_number_id"] = "1"
    ctx.http_responses = [
        {"ok": False, "status": 429, "text": "{}"},
        {"ok": False, "status": 500, "text": "{}"},
        {"ok": True, "status": 200, "text": json.dumps({"messages": [{"id": "wamid.ok"}]})},
    ]
    ok, detail = wa.action_send({"to": "79001234567", "text": "hi"}, {})
    assert ok and "wamid.ok" in detail
    assert sleeps[0] == wa.BACKOFF_S[0] and sleeps[1] == wa.BACKOFF_S[1]


def test_placeholder_fill(wa):
    assert wa._fill("Hello {text}!", {"llm_output": "world"}) == "Hello world!"
    assert wa._fill("no placeholder", {}) == "no placeholder"


# ---------------------------------------------------------------------------
# HITL: buttons -> verdicts, transport announcer, standalone approvals
# ---------------------------------------------------------------------------
def test_ingest_button_reply_resolves_verdict(wa, ctx):
    wa.TARELGO.bind(ctx)
    ctx._cfg["waba_admin_ids"] = "79001234567"
    msg = {"from": "79001234567", "id": "wamid.in", "type": "interactive",
           "interactive": {"type": "button_reply",
                           "button_reply": {"id": "tarelgo:approve:12", "title": "✅ Approve"}}}
    raw = json.dumps({"object": "whatsapp_business_account",
                      "entry": [{"changes": [{"value": {"messages": [msg]}}]}]})
    wa.on_ingest(ctx, {"raw_text": raw, "headers": {}, "json": json.loads(raw)})
    assert ctx.resolved == [{"id": 12, "approved": True, "by": "tarelgo:whatsapp:79001234567"}]


def test_ingest_text_command_reject(wa, ctx):
    wa.TARELGO.bind(ctx)
    ctx._cfg["waba_admin_ids"] = "79001234567"
    wa._handle_message({"from": "79001234567", "id": "m2", "type": "text",
                        "text": {"body": "reject 13"}})
    assert ctx.resolved == [{"id": 13, "approved": False, "by": "tarelgo:whatsapp:79001234567"}]


def test_non_allowlisted_refused(wa, ctx):
    wa.TARELGO.bind(ctx)
    ctx._cfg["waba_admin_ids"] = "111"
    wa._handle_message({"from": "222", "id": "m3", "type": "text", "text": {"body": "approve 5"}})
    assert ctx.resolved == []
    assert any(rec["event"] == "verdict.refused" for rec in ctx.audit_lines())
    assert any("refused" in msg for _, msg in ctx.logs)


def test_custom_verdict_emits_event_only(wa, ctx):
    wa.TARELGO.bind(ctx)
    ctx._cfg["waba_admin_ids"] = "222"
    wa._handle_message({"from": "222", "id": "m4", "type": "interactive",
                        "interactive": {"type": "button_reply",
                                        "button_reply": {"id": "tarelgo:custom:report", "title": "Report"}}})
    assert ctx.resolved == []
    assert any(n.endswith("custom_reply") for n, _ in ctx.events)


def test_hitl_action_creates_and_announces(wa, ctx, monkeypatch):
    monkeypatch.setattr(wa.time, "sleep", lambda s: None)
    wa.TARELGO.bind(ctx)
    ctx._secrets["waba_access_token"] = "tok"
    ctx._cfg["waba_number_id"] = "1"
    ctx._cfg["waba_hitl_chat_id"] = "79001234567"
    ok, detail = wa.action_hitl({"prompt": "Deploy to prod?"}, {})
    assert ok and "#42" in detail
    assert ctx.requests[0]["prompt"] == "Deploy to prod?"
    last = json.loads(ctx.http_calls[-1]["body"])
    assert [b["reply"]["id"] for b in last["interactive"]["action"]["buttons"]] == \
        ["tarelgo:approve:42", "tarelgo:reject:42"]


def test_transport_announces_and_prunes(wa, ctx, monkeypatch):
    monkeypatch.setattr(wa.time, "sleep", lambda s: None)
    wa.TARELGO.bind(ctx)
    ctx._secrets["waba_access_token"] = "tok"
    ctx._cfg["waba_number_id"] = "1"
    ctx._cfg["waba_hitl_chat_id"] = "79001234567"
    ctx.pending_approvals = [{"id": 7, "prompt": "P?", "agent_name": "aiki-1",
                              "run_id": 3, "expires_at": "soon"}]
    wa._announce_pending()
    assert 7 in wa.TARELGO.seen
    body = json.loads(ctx.http_calls[-1]["body"])
    assert "P?" in body["interactive"]["body"]["text"]
    ctx.pending_approvals = []
    wa._announce_pending()
    assert wa.TARELGO.seen == set()  # resolved approvals are pruned


def test_chat_read_from_cache(wa, ctx):
    wa.TARELGO.bind(ctx)
    wa._handle_message({"from": "79001234567", "id": "m9", "type": "text",
                        "text": {"body": "hello there"}})
    ok, detail = wa.action_chat_read({"count": 5}, {})
    assert ok and "hello there" in detail
