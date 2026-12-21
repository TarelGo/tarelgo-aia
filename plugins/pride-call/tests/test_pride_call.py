"""pride-call offline tests: HITL execute-on-approve, the daily fuse,
provider adapters, phone masking, TTS routing."""
import json
import time

import pytest


# ---------------------------------------------------------------------------
# the fuse (daily call limit)
# ---------------------------------------------------------------------------
def test_fuse_blocks_after_limit(pc, ctx):
    ctx._cfg["pc_daily_call_limit"] = "2"
    for _ in range(2):
        pc.TARELGO.fuse_fire()
    ok, payload = pc.pc_call({"to": "+79001234567", "message": "hello"})
    assert ok is False and "daily call limit reached (2/2)" in payload
    assert ctx.http_calls == [] and ctx.requests == []


def test_fuse_zero_is_unlimited_with_warning(pc, ctx):
    ctx._cfg["pc_daily_call_limit"] = "0"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"sid": "CA1", "status": "queued"})})
    ok, _ = pc.pc_call({"to": "+79001234567", "message": "hello", "hitl": False})
    assert ok is True
    assert any(lv == "warn" and "fuse is OFF" in m for lv, m in ctx.logs)


# ---------------------------------------------------------------------------
# HITL: a call is a side effect on a human
# ---------------------------------------------------------------------------
def test_call_defers_by_default(pc, ctx):
    ok, card = pc.pc_call({"to": "+79001234567", "message": "meeting over?"})
    assert ok is True and card["deferred"] is True
    assert ctx.http_calls == []          # nothing dialed yet
    assert len(ctx.requests) == 1
    assert "pride-call" in ctx.requests[0]["prompt"]
    # the phone number is masked in the audit trail
    dump = json.dumps(ctx.audit_lines(), ensure_ascii=False)
    assert "+79001234567" not in dump and "+79•••4567" in dump


def test_approved_call_places_twilio_say(pc, ctx):
    ok, card = pc.pc_call({"to": "+79001234567", "message": "time to head home"})
    ctx.approve(card["approval_id"])
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"sid": "CA9", "status": "queued"})})
    pc._hitl_tick()
    assert pc.TARELGO.ops == {}
    call = ctx.http_calls[0]
    assert call["url"].endswith("/Accounts/AC123/Calls.json")
    assert "To=%2B79001234567" in call["body"] or "To=+79001234567" in call["body"]
    assert "time to head home" in call["body"]  # TwiML <Say>
    assert pc.TARELGO.calls_today() == 1  # the fuse fired
    events = [n for n, _ in ctx.events]
    assert "custom.tarelgo.pridecall.call.pending" in events
    assert "custom.tarelgo.pridecall.call.executed" in events


def test_approved_call_with_audio_url_plays(pc, ctx):
    ok, card = pc.pc_call({"to": "+79001234567", "audio_url": "http://lan/tts/hello.wav"})
    ctx.approve(card["approval_id"])
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"sid": "CA10", "status": "queued"})})
    pc._hitl_tick()
    assert "<Play>http://lan/tts/hello.wav</Play>" in ctx.http_calls[0]["body"]


def test_rejected_call_is_never_dialed(pc, ctx):
    ok, card = pc.pc_call({"to": "+79001234567", "message": "spam"})
    ctx.reject(card["approval_id"])
    pc._hitl_tick()
    assert pc.TARELGO.ops == {}
    assert ctx.http_calls == []
    assert pc.TARELGO.stats["rejected"] == 1
    assert any(a["event"] == "deferred.rejected" and a["reason"] == "human rejected"
               for a in ctx.audit_lines())


def test_ttl_silence_rejects_the_call(pc, ctx):
    ok, card = pc.pc_call({"to": "+79001234567", "message": "tick"})
    aid = str(card["approval_id"])
    pc.TARELGO.ops[aid]["expires"] = time.time() - 5
    pc._hitl_tick()
    assert aid not in pc.TARELGO.ops
    assert any(a["event"] == "deferred.rejected" and "TTL" in a["reason"]
               for a in ctx.audit_lines())


def test_hitl_override_per_call(pc, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"sid": "CA11"})})
    ok, card = pc.pc_call({"to": "+79001234567", "message": "call me now", "hitl": False})
    assert ok is True and not card.get("deferred")
    assert ctx.requests == [] and ctx.http_calls


# ---------------------------------------------------------------------------
# provider adapters
# ---------------------------------------------------------------------------
def test_unknown_provider_is_a_clean_error(pc, ctx):
    ctx._cfg["pc_tel_provider"] = "skype"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({})})
    ok, payload = pc.pc_call({"to": "+79001234567", "message": "x", "hitl": False})
    assert ok is False and "unknown telephony provider skype" in payload


def test_voximplant_template_adapter(pc, ctx):
    ctx._cfg["pc_tel_provider"] = "voximplant"
    ctx._secrets.update({"voximplant_account_id": "42", "voximplant_api_key": "vk"})
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"result": True})})
    ok, card = pc.pc_call({"to": "rule:222", "message": "hello", "hitl": False})
    assert ok is True and card["provider"] == "voximplant"
    body = json.loads(ctx.http_calls[0]["body"])
    assert body["account_id"] == "42" and "hello" in body["script_text"]


def test_zadarma_signature_header(pc, ctx):
    ctx._cfg["pc_tel_provider"] = "zadarma"
    ctx._secrets.update({"zadarma_key": "zk", "zadarma_secret": "zs"})
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"id": "zd1"})})
    ok, card = pc.pc_call({"to": "+79001234567", "message": "from Zadarma", "hitl": False})
    assert ok is True and card["provider"] == "zadarma"
    auth = ctx.http_calls[0]["headers"]["Authorization"]
    assert auth.startswith("zk:") and len(auth.split(":")[1]) == 32  # md5 hex


def test_sip_webhook_carries_json(pc, ctx):
    ctx._cfg["pc_tel_provider"] = "sip-webhook"
    ctx._cfg["pc_sip_webhook_url"] = "http://127.0.0.1:8797/call"
    ctx._secrets["sip_webhook_token"] = "stok"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"call_id": "sip1"})})
    ok, card = pc.pc_call({"to": "201", "message": "line busy", "hitl": False})
    assert ok is True and card["call_id"] == "sip1"
    assert ctx.http_calls[0]["url"].endswith("/call")
    assert ctx.http_calls[0]["headers"]["Authorization"] == "Bearer stok"
    body = json.loads(ctx.http_calls[0]["body"])
    assert body["to"] == "201" and "line busy" in body["message"]


def test_twilio_http_error_surfaces(pc, ctx):
    ctx.queue({"ok": False, "status": 400, "text": "", "error": "bad number"})
    ok, payload = pc.pc_call({"to": "+79001234567", "message": "x", "hitl": False})
    assert ok is False and "twilio -> HTTP 400" in payload


# ---------------------------------------------------------------------------
# TTS
# ---------------------------------------------------------------------------
def test_tts_none_is_a_clean_error(pc, ctx):
    ok, payload = pc.pc_tts({"text": "hello"})
    assert ok is False and "pick a TTS provider" in payload


def test_tts_piper_bridge(pc, ctx):
    ctx._cfg["pc_tts_provider"] = "piper-bridge"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"audio_url": "http://127.0.0.1:8796/audio/1.wav", "bytes": 42000})})
    ok, card = pc.pc_tts({"text": "hello, pride"})
    assert ok is True and card["provider"] == "piper-bridge"
    assert card["audio_url"].endswith("/1.wav")
    body = json.loads(ctx.http_calls[0]["body"])
    assert body["text"] == "hello, pride" and body["lang"] == "ru-RU"


def test_tts_elevenlabs_stores_audio(pc, ctx):
    ctx._cfg["pc_tts_provider"] = "elevenlabs"
    ctx._secrets["elevenlabs_key"] = "elkey"
    ctx.queue({"ok": True, "status": 200, "text": "RIFF-audio-bytes"})
    ok, card = pc.pc_tts({"text": "word"})
    assert ok is True and card["provider"] == "elevenlabs"
    assert card["bytes"] == len("RIFF-audio-bytes")
    raw = open(card["path"], "rb").read()
    assert raw == b"RIFF-audio-bytes"
    assert ctx.http_calls[0]["headers"]["xi-api-key"] == "elkey"


def test_tts_openai_and_yandex(pc, ctx):
    ctx._cfg["pc_tts_provider"] = "openai"
    ctx._secrets["pridecall_openai_key"] = "okey"
    ctx.queue({"ok": True, "status": 200, "text": "OGG"})
    ok, card = pc.pc_tts({"text": "one"})
    assert ok is True and card["provider"] == "openai"
    ctx._cfg["pc_tts_provider"] = "yandex-speechkit"
    ctx._secrets.update({"yandex_speechkit_api_key": "ykey", "yandex_folder_id": "f1"})
    ctx.queue({"ok": True, "status": 200, "text": "LPCM"})
    ok, card = pc.pc_tts({"text": "two"})
    assert ok is True and card["provider"] == "yandex-speechkit"
    assert "Api-Key ykey" == ctx.http_calls[1]["headers"]["Authorization"]
    assert "folderId=f1" in ctx.http_calls[1]["body"]


def test_tts_missing_secret_is_clean(pc, ctx):
    ctx._cfg["pc_tts_provider"] = "elevenlabs"
    ok, payload = pc.pc_tts({"text": "hello"})
    assert ok is False and "missing secret" in payload


def test_tts_too_long_refused(pc, ctx):
    ctx._cfg["pc_tts_provider"] = "openai"
    ok, payload = pc.pc_tts({"text": "x" * 1300})
    assert ok is False and "1200" in payload


# ---------------------------------------------------------------------------
# play / hangup / status
# ---------------------------------------------------------------------------
def test_play_and_hangup_twilio(pc, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"status": "in-progress"})})
    ok, card = pc.pc_play({"call_id": "CA9", "audio_url": "http://lan/a.wav"})
    assert ok is True and card["playing"].endswith("/a.wav")
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"status": "completed"})})
    ok, card = pc.pc_hangup({"call_id": "CA9"})
    assert ok is True and card["status"] == "completed"
    assert "/Calls/CA9.json" in ctx.http_calls[0]["url"]
    assert ctx.http_calls[1]["body"] == "Status=completed"


def test_play_needs_call_id_and_url(pc, ctx):
    ok, payload = pc.pc_play({"call_id": "CA9"})
    assert ok is False and "audio_url" in payload


def test_status_card(pc, ctx):
    ctx._cfg["pc_daily_call_limit"] = "5"
    ok, card = pc.pc_status({})
    assert ok is True
    assert card["calls_today"] == 0 and card["calls_left"] == 5
    assert card["provider"] == "twilio" and card["stamp"] == "tarelgo:pride-call:v1"


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------
def test_on_load_reports_providers_and_fuse(pc, ctx):
    pc.on_load(ctx)
    joined = " ".join(m for _, m in ctx.logs)
    assert "twilio" in joined and "fuse 10 calls/day" in joined
    assert pc.TARELGO.thread is not None
    assert pc.TARELGO.thread.name == "tarelgo-pridecall-hitl"


def test_mask_phone(pc):
    assert pc.mask_phone("+79001234567") == "+79•••4567"
    assert pc.mask_phone("12345") == "•••2345"
    assert pc.mask_phone("") == ""
