"""courier offline tests: provider adapters, classifier engines, digest with
the persistent cursor, body privacy."""
import json

import pytest


# ---------------------------------------------------------------------------
# the classifier (heuristic — deterministic)
# ---------------------------------------------------------------------------
def test_heuristic_urgent(cr):
    r = cr.classify_heuristic("URGENT: server down, deadline today 18:00")
    assert r["category"] == "urgent" and r["score"] >= 4
    assert "urgent" in r["reasons"]


def test_heuristic_important(cr):
    r = cr.classify_heuristic("Invoice for March, please pay it before the end of the week")
    assert r["category"] == "important"


def test_heuristic_spam(cr):
    r = cr.classify_heuristic("WINNING! Million, prize, lottery, bitcoin")
    assert r["category"] == "spam"


def test_heuristic_noise(cr):
    r = cr.classify_heuristic("Newsletter: documentation update on the site")
    assert r["category"] == "noise"


def test_engine_switch_auto_neuro(cr, ctx):
    ctx._cfg["mail_classify_engine"] = "auto"
    ctx.gt = lambda prompt: '{"category": "urgent", "score": 5, "reason": "incident"}'
    r = cr.classify_engine("something crashed")
    assert r["engine"] == "neuro" and r["category"] == "urgent"


def test_engine_auto_falls_back_to_heuristic(cr, ctx):
    ctx._cfg["mail_classify_engine"] = "auto"
    ctx.gt = lambda prompt: "not-a-json reply"
    r = cr.classify_engine("URGENT deadline")
    assert r["engine"] == "heuristic" and "fallback" in r.get("note", "")


def test_classify_neuro_unavailable_notes_it(cr, ctx):
    ctx._cfg["mail_classify_engine"] = "auto"
    ctx.generate_text = None  # the kernel exposes no NEURO here
    r = cr.classify_engine("URGENT deadline")
    assert r["engine"] == "heuristic" and "not available" in r.get("note", "")


def test_mail_classify_message_shape(cr, ctx):
    ok, card = cr.mail_classify({"message": {"id": "m1", "subject": "Urgent application",
                                             "snippet": "action required"}})
    assert ok is True and card["message_id"] == "m1"
    assert card["subject"] == "Urgent application"
    assert card["category"] in ("urgent", "important")


def test_mail_classify_needs_input(cr):
    ok, payload = cr.mail_classify({})
    assert ok is False and "params.text" in payload


# ---------------------------------------------------------------------------
# provider adapters
# ---------------------------------------------------------------------------
def test_bridge_imap_list(cr, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"messages": [
        {"id": "1", "subject": "Invoice", "from": "bill@x.ru", "date": "2026-12-17T10:00:00Z",
         "unread": True, "snippet": "please pay"},
        {"id": "2", "subject": "Meeting", "from": "boss@x.ru", "date": "2026-12-17T09:00:00Z",
         "unread": False, "snippet": "notes attached"}]})})
    ok, card = cr.mail_list({})
    assert ok is True and card["count"] == 2
    assert card["messages"][0]["from"] == "bill@x.ru"
    assert ctx.http_calls[0]["headers"]["X-Bridge-Token"] == "btok"


def test_gmail_list_uses_bearer_and_label(cr, ctx):
    ctx._cfg["mail_provider"] = "gmail"
    ctx._secrets["courier_gmail_token"] = "gtok"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"messages": [{"id": "gm1"}, {"id": "gm2"}]})})
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({
        "id": "gm1", "snippet": "hello", "labelIds": ["INBOX", "UNREAD"],
        "payload": {"headers": [{"name": "Subject", "value": "Invoice"},
                                {"name": "From", "value": "a@b.c"},
                                {"name": "Date", "value": "Thu, 17 Dec 2026 08:00:00 +0000"}]}})})
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({
        "id": "gm2", "snippet": "hi", "labelIds": ["INBOX"],
        "payload": {"headers": [{"name": "Subject", "value": "Report"},
                                {"name": "From", "value": "c@d.e"}]}})})
    ok, card = cr.mail_list({})
    assert ok is True and card["count"] == 2
    assert ctx.http_calls[0]["url"].startswith("https://gmail.googleapis.com/")
    assert "labelIds=INBOX" in ctx.http_calls[0]["url"]
    assert ctx.http_calls[0]["headers"]["Authorization"] == "Bearer gtok"
    assert card["messages"][0]["unread"] is True


def test_graph_list_with_filter(cr, ctx):
    ctx._cfg["mail_provider"] = "graph"
    ctx._secrets["courier_graph_token"] = "gtok2"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"value": [
        {"id": "AA", "subject": "Weekly report", "from": {"emailAddress": {"address": "x@y.z"}},
         "receivedDateTime": "2026-12-17T10:00:00Z", "isRead": False,
         "bodyPreview": "preview"}]})})
    ok, card = cr.mail_list({"unread_only": True})
    assert ok is True
    assert "isRead eq false" in ctx.http_calls[0]["url"]
    assert card["messages"][0]["unread"] is True


def test_unknown_provider_clean_error(cr, ctx):
    ctx._cfg["mail_provider"] = "yahoo"
    ok, payload = cr.mail_list({})
    assert ok is False and "unknown mail provider yahoo" in payload


def test_missing_token_clean_error(cr, ctx):
    ctx._cfg["mail_provider"] = "gmail"
    ok, payload = cr.mail_list({})
    assert ok is False and "missing secret" in payload


# ---------------------------------------------------------------------------
# read / search
# ---------------------------------------------------------------------------
def test_mail_read_bridge_and_privacy(cr, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({
        "subject": "Invoice #42", "from": "bill@x.ru", "date": "2026-12-17",
        "body": "SECRET_EMAIL_BODY " * 50})})
    ctx._cfg["mail_body_max_chars"] = "120"
    ok, card = cr.mail_read({"id": "1"})
    assert ok is True and card["clipped"] is True
    assert len(card["body"]) <= 121  # clip happens before the return
    dump = json.dumps(ctx.audit_lines(), ensure_ascii=False)
    assert "SECRET_EMAIL_BODY" not in dump      # the body never hits the audit
    assert "Invoice #42" in dump                        # subject is fine


def test_mail_read_needs_id(cr):
    ok, payload = cr.mail_read({})
    assert ok is False and "params.id" in payload


def test_mail_search_bridge(cr, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"messages": []})})
    ok, card = cr.mail_search({"query": "invoice"})
    assert ok is True and card["count"] == 0
    body = json.loads(ctx.http_calls[0]["body"])
    assert body["query"] == "invoice"


def test_mail_search_needs_query(cr):
    ok, payload = cr.mail_search({})
    assert ok is False and "params.query" in payload


# ---------------------------------------------------------------------------
# the digest + persistent cursor
# ---------------------------------------------------------------------------
def _seed_inbox(cr, ctx, n=3):
    msgs = []
    for i in range(n):
        msgs.append({"id": str(i), "subject": "URGENT incident" if i == 0 else f"Invoice {i}",
                     "from": f"u{i}@x.ru", "date": f"2026-12-1{7+i}T10:00:00Z",
                     "unread": True, "snippet": "deadline" if i == 0 else "please pay"})
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"messages": msgs})})


def test_digest_composes_and_saves_cursor(cr, ctx):
    _seed_inbox(cr, ctx, 3)
    ok, card = cr.mail_digest({})
    assert ok is True and card["new_count"] == 3
    assert card["top"][0]["category"] == "urgent"       # urgent sorts first
    assert card["spam_count"] == 0
    assert "URGENT incident" in card["digest_text"]
    assert cr.TARELGO.load_cursor("bridge-imap") == "2026-12-19T10:00:00Z"  # newest


def test_digest_skips_seen_mail_on_second_run(cr, ctx):
    _seed_inbox(cr, ctx, 3)
    cr.mail_digest({})
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"messages": [
        {"id": "3", "subject": "URGENT new", "from": "u3@x.ru",
         "date": "2026-12-20T10:00:00Z", "unread": True, "snippet": "deadline"}]})})
    ok, card = cr.mail_digest({})
    assert ok is True and card["new_count"] == 1  # the cursor filtered the old three


def test_digest_counts_spam_without_quoting(cr, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"messages": [
        {"id": "9", "subject": "WIN a MILLION", "from": "spam@x.ru",
         "date": "2026-12-20T10:00:00Z", "unread": True, "snippet": "prize lottery"}]})})
    ok, card = cr.mail_digest({})
    assert ok is True and card["spam_count"] == 1 and card["top"] == []
    assert "WIN" not in card["digest_text"]


def test_digest_empty_mailbox_is_calm(cr, ctx):
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"messages": []})})
    ok, card = cr.mail_digest({})
    assert ok is True and "inbox is calm" in card["digest_text"]


def test_digest_emit_and_audit(cr, ctx):
    _seed_inbox(cr, ctx, 2)
    cr.mail_digest({})
    assert "custom.tarelgo.courier.digest.ready" in [n for n, _ in ctx.events]
    assert any(a["event"] == "mail.digest" for a in ctx.audit_lines())


def test_digest_self_handoff_via_action_call(cr, ctx):
    ctx._cfg["mail_digest_send"] = "true"
    handed = {}
    ctx.ac = lambda act, params: handed.update({"act": act, **params}) or {"ok": True}
    _seed_inbox(cr, ctx, 1)
    ok, card = cr.mail_digest({})
    assert ok is True and card["handoff"] == "notify_send"
    assert handed["act"] == "notify_send"


def test_digest_handoff_without_action_call_note(cr, ctx):
    # a kernel without ctx.action_call: shadow the method with None
    ctx.ac = None
    ctx.action_call = None
    ctx._cfg["mail_digest_send"] = "true"
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({"messages": [
        {"id": "1", "subject": "Invoice", "from": "u@x.ru",
         "date": "2026-12-20T10:00:00Z", "unread": True, "snippet": "please pay"}]})})
    ok, card = cr.mail_digest({})
    assert ok is True and "deliver via the Trail" in card["handoff"]


# ---------------------------------------------------------------------------
# lifecycle / stamp
# ---------------------------------------------------------------------------
def test_on_load_line(cr, ctx):
    cr.on_load(ctx)
    joined = " ".join(m for _, m in ctx.logs)
    assert "bridge-imap" in joined and "READ-ONLY" in joined


def test_stamp_on_audit(cr, ctx):
    cr.mail_classify({"text": "urgent"})
    assert all(a.get("stamp") == "tarelgo:courier:v1" for a in ctx.audit_lines())
