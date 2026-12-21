"""web-eye offline tests: allowlist fail-closed, HITL execute-on-approve,
value privacy, extract clipping, provider routing, degraded bridge."""
import json
import time

import pytest


# ---------------------------------------------------------------------------
# domain allowlist — fail-closed
# ---------------------------------------------------------------------------
def test_empty_allowlist_refuses_everything(eye, ctx):
    ctx._cfg["we_domain_allowlist"] = ""
    ok, payload = eye.we_open({"url": "https://booking.example.com/x"})
    assert ok is False
    assert "not in we_domain_allowlist" in payload
    assert any(a["event"] == "browser.refused" for a in ctx.audit_lines())
    assert ctx.http_calls == []  # nothing reached the bridge


def test_allowlist_blocks_foreign_host(eye, ctx):
    ok, payload = eye.we_open({"url": "https://evil.example.org/"})
    assert ok is False and "not in we_domain_allowlist" in payload


def test_allowlist_glob_passes_and_normalizes_url(eye, ctx):
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"page_id": "p1", "title": "Book", "url": "https://booking.example.ru/cart"})})
    ok, card = eye.we_open({"url": "booking.example.ru/cart"})
    assert ok is True
    assert card["page_id"] == "p1" and card["url"].startswith("https://booking.example.ru")
    assert ctx.http_calls[0]["url"].startswith("http://127.0.0.1:8795/open")
    assert ctx.http_calls[0]["headers"]["X-Bridge-Token"] == "tok"


def test_open_without_scheme_gets_https(eye, ctx):
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"page_id": "p2", "title": "T", "url": "https://shop.example.com/a"})})
    eye.we_open({"url": "shop.example.com/a"})
    assert json.loads(ctx.http_calls[0]["body"])["url"] == "https://shop.example.com/a"


# ---------------------------------------------------------------------------
# extract / click
# ---------------------------------------------------------------------------
def test_extract_clips_long_text(eye, ctx):
    ctx._cfg["we_extract_max_chars"] = "100"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"title": "Order", "text": "x" * 500})})
    ok, card = eye.we_extract({"page_id": "p1", "mode": "text"})
    assert ok is True
    assert card["result"].startswith("x" * 100)
    assert "[TRUNCATED]" in card["result"]


def test_extract_links_mode_returns_items(eye, ctx):
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"title": "L", "items": [{"text": "Cart", "href": "https://shop.example.com/cart"}]})})
    ok, card = eye.we_extract({"page_id": "p1", "mode": "links"})
    assert ok is True and card["result"][0]["href"].endswith("/cart")


def test_click_without_selector_or_text_fails(eye, ctx):
    ok, payload = eye.we_click({"page_id": "p1"})
    assert ok is False and "selector" in payload


def test_click_reaches_bridge(eye, ctx):
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"clicked": True, "navigation": {"url": "https://shop.example.com/2"}})})
    ok, card = eye.we_click({"page_id": "p1", "text": "Buy"})
    assert ok is True and card["submit"] is False
    body = json.loads(ctx.http_calls[0]["body"])
    assert body == {"page_id": "p1", "selector": "", "text": "Buy", "submit": False}


# ---------------------------------------------------------------------------
# HITL: submit=true defers, executes on approve, silence is a reject
# ---------------------------------------------------------------------------
def test_fill_submit_defers_to_approval(eye, ctx):
    ok, card = eye.we_fill({"page_id": "p1",
                            "fields": {"#name": "Volodymyr", "#card": "4111 1111 1111 1111"},
                            "submit": True})
    assert ok is True and card["deferred"] is True
    assert ctx.requests and "we_fill" in ctx.requests[0]["prompt"]
    # values never hit the audit trail
    dump = json.dumps(ctx.audit_lines(), ensure_ascii=False)
    assert "4111" not in dump and "Volodymyr" not in dump
    assert "#name" in dump and "#card" in dump  # field NAMES are fine
    assert eye.TARELGO.ops and len(eye.TARELGO.ops) == 1


def test_fill_without_submit_needs_no_human(eye, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"filled": 2, "submitted": False})})
    ok, card = eye.we_fill({"page_id": "p1", "fields": {"#name": "A"}})
    assert ok is True and not card.get("deferred") and card["filled"] == 1
    assert ctx.requests == []


def test_approved_deferred_fill_executes(eye, ctx):
    ok, card = eye.we_fill({"page_id": "p1", "fields": {"#name": "A", "#phone": "+7"}, "submit": True})
    aid = card["approval_id"]
    ctx.approve(aid)
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"filled": 2, "submitted": True, "url": "https://shop.example.com/done"})})
    eye._hitl_tick()
    assert eye.TARELGO.ops == {}
    body = json.loads(ctx.http_calls[0]["body"])
    assert body["submit"] is True and body["fields"]["#name"] == "A"
    events = [n for n, _ in ctx.events]
    assert "custom.tarelgo.webeye.deferred.pending" in events
    assert "custom.tarelgo.webeye.deferred.executed" in events
    assert any(a["event"] == "deferred.executed" for a in ctx.audit_lines())


def test_rejected_deferred_click_is_dropped(eye, ctx):
    ok, card = eye.we_click({"page_id": "p1", "text": "Pay", "submit": True})
    ctx.reject(card["approval_id"])
    eye._hitl_tick()
    assert eye.TARELGO.ops == {}
    assert ctx.http_calls == []  # the click never happened
    assert any(a["event"] == "deferred.rejected" and a["reason"] == "human rejected"
               for a in ctx.audit_lines())


def test_ttl_silence_is_a_reject(eye, ctx):
    ok, card = eye.we_click({"page_id": "p1", "text": "Pay", "submit": True})
    aid = str(card["approval_id"])
    eye.TARELGO.ops[aid]["expires"] = time.time() - 10
    eye._hitl_tick()
    assert aid not in eye.TARELGO.ops
    assert any(a["event"] == "deferred.rejected" and "TTL" in a["reason"]
               for a in ctx.audit_lines())


def test_hitl_can_be_disabled_per_call(eye, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"clicked": True})})
    ok, card = eye.we_click({"page_id": "p1", "text": "Pay", "submit": True, "hitl": False})
    assert ok is True and not card.get("deferred")
    assert ctx.requests == []


# ---------------------------------------------------------------------------
# vision providers
# ---------------------------------------------------------------------------
def test_ocr_via_bridge_tesseract(eye, ctx):
    ctx._cfg["we_provider"] = "bridge-tesseract"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"text": "TOTAL: 1,240 RUB", "confidence": 0.93})})
    ok, card = eye.we_ocr({"page_id": "p1"})
    assert ok is True and card["provider"] == "bridge-tesseract"
    assert "1,240" in card["text"]
    assert any(a["event"] == "vision.ocr" for a in ctx.audit_lines())


def test_ocr_google_vision_needs_key_and_uses_allowlisted_host(eye, ctx):
    ctx._cfg["we_provider"] = "google-vision"
    ctx._secrets["webeye_google_vision_key"] = "gkey"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"responses": [{"fullTextAnnotation": {"text": "TOTAL 42"}}]})})
    ok, card = eye.we_ocr({"image_url": "https://shop.example.com/receipt.png"})
    assert ok is True and card["text"] == "TOTAL 42"
    assert ctx.http_calls[0]["url"].startswith("https://vision.googleapis.com/")
    assert "gkey" in ctx.http_calls[0]["url"]


def test_ocr_missing_secret_is_a_clean_error(eye, ctx):
    ctx._cfg["we_provider"] = "google-vision"
    ok, payload = eye.we_ocr({"image_url": "https://shop.example.com/r.png"})
    assert ok is False and "missing secret" in payload


def test_ocr_yandex_vision(eye, ctx):
    ctx._cfg["we_provider"] = "yandex-vision"
    ctx._secrets["webeye_yandex_vision_key"] = "ykey"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"results": [{"results": [
                   {"textDetection": {"fullText": "Sales receipt"}}]}]})})
    ok, card = eye.we_ocr({"image_b64": "AAAA"})
    assert ok is True and "Sales receipt" in card["text"]
    assert ctx.http_calls[0]["url"].startswith("https://vision.api.cloud.yandex.net/")
    assert ctx.http_calls[0]["headers"]["Authorization"] == "Api-Key ykey"


def test_ocr_baidu_two_step(eye, ctx):
    ctx._cfg["we_provider"] = "baidu-ocr"
    ctx._secrets["webeye_baidu_ocr_api_key"] = "ak"
    ctx._secrets["webeye_baidu_ocr_secret_key"] = "sk"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"access_token": "btok"})})
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"words_result": [{"words": "欢迎"}, {"words": "回来"}]})})
    ok, card = eye.we_ocr({"image_b64": "QUJD"})
    assert ok is True and card["text"] == "欢迎\n回来"
    assert "oauth/2.0/token" in ctx.http_calls[0]["url"]
    assert "general_basic" in ctx.http_calls[1]["url"] and "btok" in ctx.http_calls[1]["url"]


def test_describe_non_google_provider_returns_ocr_with_note(eye, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"text": "receipt", "confidence": 0.9})})
    ok, card = eye.we_describe({"page_id": "p1"})
    assert ok is True and card["labels"] == [] and "OCR-only" in card["note"]


def test_bridge_down_is_a_clean_degraded_error(eye, ctx):
    ctx.http_responses.clear()

    def boom(*a, **k):
        raise ConnectionError("refused")
    ctx.http = boom
    ok, payload = eye.we_open({"url": "https://booking.example.ru/x"})
    assert ok is False and "bridge unreachable" in payload
    assert eye.TARELGO.degraded["bridge"] is True


# ---------------------------------------------------------------------------
# lifecycle / stats
# ---------------------------------------------------------------------------
def test_on_load_reports_empty_allowlist_as_fail_closed(eye, ctx):
    ctx._cfg["we_domain_allowlist"] = ""
    eye.on_load(ctx)
    joined = " ".join(m for _, m in ctx.logs)
    assert "EMPTY" in joined and "fail-closed" in joined
    assert eye.TARELGO.thread is not None and eye.TARELGO.thread.name == "tarelgo-webeye-hitl"


def test_stats_and_stamp(eye, ctx):
    assert eye.TARELGO_EYE_STAMP == "tarelgo:web-eye:v1"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"page_id": "p", "title": "t", "url": "u"})})
    eye.we_open({"url": "https://shop.example.com/"})
    assert eye.TARELGO.stats["open"] == 1
    assert all(a.get("stamp") == "tarelgo:web-eye:v1" for a in ctx.audit_lines())
