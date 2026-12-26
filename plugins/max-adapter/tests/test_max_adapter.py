"""Offline tests for the max-adapter (secret + callbacks + backoff + marker)."""
import json

import pytest


# ---------------------------------------------------------------------------
# Inbound secret (fail-closed) + verdict payload parsing
# ---------------------------------------------------------------------------
def test_ingest_secret_fail_closed(mx, ctx):
    mx.TARELGO.bind(ctx)
    upd = {"update_type": "message_callback"}
    # secret unset -> reject
    with pytest.raises(PermissionError):
        mx.on_ingest(ctx, {"headers": {"x-max-bot-api-secret": ""}, "json": upd})
    # secret set but wrong -> reject
    ctx._secrets["max_webhook_secret"] = "real-secret"
    with pytest.raises(PermissionError):
        mx.on_ingest(ctx, {"headers": {"x-max-bot-api-secret": "wrong"}, "json": upd})
    assert any("rejected" in rec["event"] for rec in ctx.audit_lines())
    # matching secret -> accepted and processed
    mx.on_ingest(ctx, {"headers": {"x-max-bot-api-secret": "real-secret"}, "json": upd})
    assert any(rec["event"] == "callback.received" for rec in ctx.audit_lines())


def test_verdict_payload_parsing(mx):
    assert mx.parse_verdict_payload("tarelgo:approve:12") == ("approve", "12")
    assert mx.parse_verdict_payload("tarelgo:reject:13") == ("reject", "13")
    assert mx.parse_verdict_payload("tarelgo:custom:report-7") == ("custom", "report-7")
    assert mx.parse_verdict_payload("something else") is None
    assert mx.parse_command_text("одобрить 12") == ("approve", "12")
    assert mx.parse_command_text("reject 13") == ("reject", "13")
    assert mx.parse_command_text("hello") is None


# ---------------------------------------------------------------------------
# Callbacks / messages -> verdicts (allowlist, attribution)
# ---------------------------------------------------------------------------
def test_callback_resolves_verdict(mx, ctx):
    mx.TARELGO.bind(ctx)
    ctx._cfg["max_admin_user_ids"] = "777"
    upd = {"update_type": "message_callback",
           "callback": {"callback_id": "cb1", "payload": "tarelgo:approve:12",
                        "user": {"user_id": 777}}}
    mx.process_update(upd)
    assert ctx.resolved == [{"id": 12, "approved": True, "by": "tarelgo:max:777"}]


def test_callback_sender_fallback_to_message_sender(mx, ctx):
    mx.TARELGO.bind(ctx)
    ctx._cfg["max_admin_user_ids"] = "777"
    upd = {"update_type": "message_callback",
           "callback": {"callback_id": "cb2", "payload": "tarelgo:reject:13"},
           "message": {"sender": {"user_id": 777}}}
    mx.process_update(upd)
    assert ctx.resolved == [{"id": 13, "approved": False, "by": "tarelgo:max:777"}]


def test_text_command_verdict(mx, ctx):
    mx.TARELGO.bind(ctx)
    ctx._cfg["max_admin_user_ids"] = "777"
    upd = {"update_type": "message_created",
           "message": {"sender": {"user_id": 777},
                       "recipient": {"chat_id": 555, "chat_type": "dialog"},
                       "body": {"text": "отклонить 13"}, "mid": "mid.x",
                       "timestamp": 1710000000}}
    mx.process_update(upd)
    assert ctx.resolved == [{"id": 13, "approved": False, "by": "tarelgo:max:777"}]
    assert mx.TARELGO.inbound[0]["chat_id"] == 555


def test_non_allowlisted_refused(mx, ctx):
    mx.TARELGO.bind(ctx)
    ctx._cfg["max_admin_user_ids"] = "111"
    upd = {"update_type": "message_callback",
           "callback": {"callback_id": "cb3", "payload": "tarelgo:approve:12",
                        "user": {"user_id": 222}}}
    mx.process_update(upd)
    assert ctx.resolved == []
    assert any(rec["event"] == "verdict.refused" for rec in ctx.audit_lines())


def test_custom_payload_emits_event(mx, ctx):
    mx.TARELGO.bind(ctx)
    ctx._cfg["max_admin_user_ids"] = "777"
    upd = {"update_type": "message_callback",
           "callback": {"callback_id": "cb4", "payload": "tarelgo:custom:report",
                        "user": {"user_id": 777}}}
    mx.process_update(upd)
    assert ctx.resolved == []
    assert any(n.endswith("custom_reply") for n, _ in ctx.events)


def test_verdict_outcome_sent_to_chat(mx, ctx):
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx._cfg["max_admin_user_ids"] = "777"
    ctx._cfg["max_hitl_chat_id"] = "555"
    upd = {"update_type": "message_callback",
           "callback": {"callback_id": "cb5", "payload": "tarelgo:approve:12",
                        "user": {"user_id": 777}}}
    mx.process_update(upd)
    sends = [c for c in ctx.http_calls if "/messages?chat_id=" in c["url"]]
    assert sends, "outcome message expected after a verdict"
    assert "#12 ✅ APPROVE" in json.loads(sends[-1]["body"])["text"]


# ---------------------------------------------------------------------------
# Sending: keyboard limits, 4000 text, 429 backoff, attachment.not.ready
# ---------------------------------------------------------------------------
def test_keyboard_limits(mx):
    buttons = [{"text": f"B{i}", "payload": f"p{i}"} for i in range(9)]
    keyboard, err = mx.build_keyboard(buttons, per_row=3)
    assert err is None and len(keyboard["payload"]["buttons"]) == 3
    assert all(len(r) == 3 for r in keyboard["payload"]["buttons"])
    keyboard, err = mx.build_keyboard([{"text": "x" * 200, "payload": "p"}])
    assert err is None and len(keyboard["payload"]["buttons"][0][0]["text"]) == 128
    keyboard, err = mx.build_keyboard([{"text": "L", "type": "link", "url": "https://a"} for _ in range(4)], per_row=7)
    assert err is None and max(len(r) for r in keyboard["payload"]["buttons"]) == 3  # link rows cap
    many = [{"text": f"B{i}", "payload": "p"} for i in range(7 * 31)]
    keyboard, err = mx.build_keyboard(many, per_row=7)
    assert keyboard is None and "30 rows" in err


def test_text_limit_4000(mx):
    body, err = mx.build_message_payload("x" * 5000)
    assert err is None and len(body["text"]) == 4000


def test_intent_and_payload_clamped(mx):
    keyboard, err = mx.build_keyboard([{"text": "✅ Одобрить", "payload": "tarelgo:approve:1",
                                        "intent": "positive"}])
    assert err is None
    btn = keyboard["payload"]["buttons"][0][0]
    assert btn["intent"] == "positive" and btn["payload"] == "tarelgo:approve:1"
    keyboard, err = mx.build_keyboard([{"text": "P", "payload": "y" * 2000}])
    assert len(keyboard["payload"]["buttons"][0][0]["payload"]) == 1024


def test_send_calls_max_api_with_auth_header(mx, ctx, monkeypatch):
    monkeypatch.setattr(mx.time, "sleep", lambda s: None)
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx._cfg["max_api_base"] = "https://platform-api2.max.ru"
    ok, detail = mx.action_send({"chat_id": 555, "text": "привет"}, {})
    assert ok and "mid.test" in detail
    call = ctx.http_calls[-1]
    assert call["url"].startswith("https://platform-api2.max.ru/messages?chat_id=555")
    assert call["headers"]["Authorization"] == "tok"  # header, not query params
    body = json.loads(call["body"])
    assert body["text"] == "привет" and body["notify"] is True


def test_429_backoff(mx, ctx, monkeypatch):
    sleeps = []
    monkeypatch.setattr(mx.time, "sleep", lambda s: sleeps.append(s))
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx.http_responses = [
        {"ok": False, "status": 429, "text": "{}"},
        {"ok": False, "status": 500, "text": "{}"},
        {"ok": True, "status": 200, "text": json.dumps({"message": {"mid": "mid.ok"}})},
    ]
    ok, detail = mx.action_send({"chat_id": 555, "text": "hi"}, {})
    assert ok and "mid.ok" in detail
    assert sleeps[0] == mx.BACKOFF_S[0]


def test_attachment_not_ready_retry(mx, ctx, monkeypatch):
    monkeypatch.setattr(mx.time, "sleep", lambda s: None)
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx.http_responses = [
        {"ok": False, "status": 400, "text": '{"code": "attachment.not.ready"}'},
        {"ok": True, "status": 200, "text": json.dumps({"message": {"mid": "mid.ready"}})},
    ]
    ok, detail = mx.action_send({"chat_id": 555, "text": "file"}, {})
    assert ok and "mid.ready" in detail
    assert len(ctx.http_calls) == 2


# ---------------------------------------------------------------------------
# HITL: card, transport announcer, standalone approvals
# ---------------------------------------------------------------------------
def test_hitl_card_buttons(mx):
    text, buttons = mx.hitl_card({"id": 9, "prompt": "P?", "agent_name": "a", "run_id": 1})
    assert buttons[0]["payload"] == "tarelgo:approve:9"
    assert buttons[1]["payload"] == "tarelgo:reject:9"
    assert buttons[0]["intent"] == "positive" and buttons[1]["intent"] == "negative"


def test_hitl_action_creates_and_announces(mx, ctx, monkeypatch):
    monkeypatch.setattr(mx.time, "sleep", lambda s: None)
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx._cfg["max_hitl_chat_id"] = "555"
    ok, detail = mx.action_hitl({"prompt": "Deploy?"}, {})
    assert ok and "#42" in detail
    body = json.loads(ctx.http_calls[-1]["body"])
    payloads = [b["payload"] for row in body["attachments"][0]["payload"]["buttons"] for b in row]
    assert payloads == ["tarelgo:approve:42", "tarelgo:reject:42"]


def test_transport_announces_and_prunes(mx, ctx, monkeypatch):
    monkeypatch.setattr(mx.time, "sleep", lambda s: None)
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx._cfg["max_hitl_chat_id"] = "555"
    ctx.pending_approvals = [{"id": 7, "prompt": "P?", "agent_name": "aiki-1",
                              "run_id": 3, "expires_at": "soon"}]
    mx._announce_pending()
    assert 7 in mx.TARELGO.seen
    ctx.pending_approvals = []
    mx._announce_pending()
    assert mx.TARELGO.seen == set()


# ---------------------------------------------------------------------------
# Transports: subscription self-heal + long polling marker
# ---------------------------------------------------------------------------
def test_subscription_self_heal(mx, ctx, monkeypatch):
    monkeypatch.setattr(mx.time, "sleep", lambda s: None)
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx._secrets["max_webhook_secret"] = "s3cret"
    ctx._cfg["ingest_url"] = "https://aia.example/ingest/max-adapter?key=k"
    # health check finds no subscription -> (re)creates it
    ctx.http_responses = [
        {"ok": True, "status": 200, "text": json.dumps({"subscriptions": []})},
        {"ok": True, "status": 200, "text": json.dumps({"success": True})},
    ]
    mx.ensure_subscription()
    created = ctx.http_calls[-1]
    assert created["method"] == "POST" and created["url"].endswith("/subscriptions")
    body = json.loads(created["body"])
    assert body["url"] == ctx._cfg["ingest_url"]
    assert body["secret"] == "s3cret"
    assert body["update_types"] == ["message_created", "message_callback", "bot_started"]
    # health check sees our URL -> no extra POST
    before = len(ctx.http_calls)
    ctx.http_responses = [{"ok": True, "status": 200,
                           "text": json.dumps({"subscriptions": [{"url": ctx._cfg["ingest_url"]}]})}]
    mx.ensure_subscription()
    assert len(ctx.http_calls) == before + 1  # only the GET


def test_long_polling_marker_persisted(mx, ctx, monkeypatch):
    monkeypatch.setattr(mx.time, "sleep", lambda s: None)
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx._cfg["max_admin_user_ids"] = "777"
    ctx.http_responses = [
        {"ok": True, "status": 200,
         "text": json.dumps({"updates": [{"update_type": "message_created",
                                          "message": {"sender": {"user_id": 777},
                                                      "recipient": {"chat_id": 1, "chat_type": "dialog"},
                                                      "body": {"text": "hi"}, "mid": "m1",
                                                      "timestamp": 1}}],
                             "marker": 12345})},
    ]
    mx.poll_once()
    marker = open(ctx.data_path("marker.txt"), encoding="utf-8").read()
    assert marker == "12345"
    ctx.http_responses = [{"ok": True, "status": 200,
                           "text": json.dumps({"updates": [], "marker": 12346})}]
    mx.poll_once()
    assert "marker=12345" in ctx.http_calls[-1]["url"]


# ---------------------------------------------------------------------------
# chat.read: NATIVE history via GET /messages
# ---------------------------------------------------------------------------
def test_chat_read_native_history(mx, ctx):
    mx.TARELGO.bind(ctx)
    ctx._secrets["max_bot_token"] = "tok"
    ctx.http_responses = [
        {"ok": True, "status": 200,
         "text": json.dumps({"messages": [
             {"sender": {"user_id": 777}, "body": {"text": "первое"}, "timestamp": 1710000000},
             {"sender": {"user_id": 888}, "body": {"text": "второе"}, "timestamp": 1710000600},
         ]})},
    ]
    ok, detail = mx.action_chat_read({"chat_id": 555, "count": 5}, {})
    assert ok
    assert "первое" in detail and "второе" in detail
    call = ctx.http_calls[-1]
    assert call["url"].startswith("https://platform-api2.max.ru/messages?chat_id=555")
    assert "GET" == call["method"]


def test_placeholder_fill(mx):
    assert mx._fill("Hello {text}", {"llm_output": "world"}) == "Hello world"
