"""scribe offline tests: fill/diff stdlib actions, the render bridge,
HITL execute-on-approve exports, artifact privacy."""
import base64
import json
import time

import pytest

FAKE_PDF = base64.b64encode(b"%PDF-1.4 fake").decode()


# ---------------------------------------------------------------------------
# doc_fill_template (stdlib)
# ---------------------------------------------------------------------------
def test_fill_substitutes_vars(sc, ctx):
    ok, card = sc.doc_fill_template({
        "template": "Application from {{fio}}, passport {{pasport}}",
        "vars": {"fio": "V. Petrov", "pasport": "45 •• ••••••"}})
    assert ok is True
    assert "V. Petrov" in card["text"] and "{{fio}}" not in card["text"]
    assert card["missing"] == []
    # the audit carries NAMES, not values
    dump = json.dumps(ctx.audit_lines(), ensure_ascii=False)
    assert "V. Petrov" not in dump and "fio" in dump


def test_fill_keeps_unknown_vars_by_default(sc, ctx):
    ok, card = sc.doc_fill_template({
        "template": "Amount: {{summa}} RUB", "vars": {}})
    assert ok is True
    assert "{{summa}}" in card["text"]          # kept — legal drafts must not lose a field
    assert card["missing"] == ["summa"]
    assert "sc_keep_unknown_vars" in card["note"]


def test_fill_blank_unknown_vars_when_configured(sc, ctx):
    ctx._cfg["sc_keep_unknown_vars"] = "false"
    ok, card = sc.doc_fill_template({"template": "A {{x}} B", "vars": {}})
    assert ok is True and card["text"] == "A  B"


def test_fill_needs_template(sc):
    ok, payload = sc.doc_fill_template({})
    assert ok is False and "params.template" in payload


# ---------------------------------------------------------------------------
# doc_edit_diff (stdlib difflib)
# ---------------------------------------------------------------------------
def test_diff_counts_lines(sc):
    ok, card = sc.doc_edit_diff({
        "old_text": "line 1\nline 2\nline 3",
        "new_text": "line 1\nline 2 corrected\nline 3\nadded line"})
    assert ok is True
    assert card["added"] == 2 and card["removed"] == 1   # the replaced line = -1/+1
    assert "-line 2" in card["diff"] and "+added line" in card["diff"]


def test_diff_clips_long_body(sc):
    ok, card = sc.doc_edit_diff({
        "old_text": "x" * 30000, "new_text": "y" * 30000})
    assert ok is True and card["clipped"] is True and "[TRUNCATED]" in card["diff"]


def test_diff_needs_input(sc):
    ok, payload = sc.doc_edit_diff({})
    assert ok is False and "params.old_text" in payload


# ---------------------------------------------------------------------------
# doc_generate_pdf via the bridge
# ---------------------------------------------------------------------------
def test_pdf_via_bridge_saved_to_fs(sc, ctx):
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"pdf_b64": FAKE_PDF, "bytes": 14})})
    ok, card = sc.doc_generate_pdf({"html": "<h1>Application</h1>", "name": "self-ban"})
    assert ok is True and card["provider"] == "bridge"
    raw = open(card["path"], "rb").read()
    assert raw == b"%PDF-1.4 fake"
    assert card["bytes"] == len(raw)
    assert ctx.http_calls[0]["url"].endswith("/pdf")
    assert ctx.http_calls[0]["headers"]["X-Bridge-Token"] == "stok"


def test_pdf_body_never_hits_audit(sc, ctx):
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"pdf_b64": FAKE_PDF, "bytes": 14})})
    sc.doc_generate_pdf({"html": "<p>SECRET_DOCUMENT_TEXT</p>", "name": "d"})
    dump = json.dumps(ctx.audit_lines(), ensure_ascii=False)
    assert "SECRET_DOCUMENT_TEXT" not in dump and "%PDF" not in dump


def test_pdf_refuses_oversized_artifact(sc, ctx):
    ctx._cfg["sc_pdf_max_kb"] = "8"
    big = base64.b64encode(b"x" * (9 * 1024)).decode()
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"pdf_b64": big, "bytes": 9 * 1024})})
    ok, payload = sc.doc_generate_pdf({"html": "<p>d</p>"})
    assert ok is False and "sc_pdf_max_kb" in payload


def test_pdf_bridge_down_clean_error(sc, ctx):
    def boom(*a, **k):
        raise ConnectionError("refused")
    ctx.http = boom
    ok, payload = sc.doc_generate_pdf({"html": "<p>d</p>"})
    assert ok is False and "bridge unreachable" in payload


def test_pdf_html_too_long(sc):
    ok, payload = sc.doc_generate_pdf({"html": "x" * 200001})
    assert ok is False and "200000" in payload


def test_pdf_unknown_provider(sc, ctx):
    ctx._cfg["sc_provider"] = "latex"
    ok, payload = sc.doc_generate_pdf({"html": "<p>d</p>"})
    assert ok is False and "unknown provider latex" in payload


def test_pdf_google_docs_flow(sc, ctx):
    ctx._cfg["sc_provider"] = "google-docs"
    ctx._secrets["scribe_google_docs_token"] = "gdoctok"
    ctx.queue({"ok": True, "status": 200,
               "text": json.dumps({"documentId": "DOC1"})})       # create
    ctx.queue({"ok": True, "status": 200, "text": json.dumps({})})  # insert
    ctx.queue({"ok": True, "status": 200, "text": "PDFBYTES"})      # export
    ok, card = sc.doc_generate_pdf({"html": "text", "name": "application"})
    assert ok is True and card["provider"] == "google-docs"
    assert ctx.http_calls[0]["url"].startswith("https://docs.googleapis.com/")
    assert "Bearer gdoctok" == ctx.http_calls[0]["headers"]["Authorization"]
    assert "export" in ctx.http_calls[2]["url"]


def test_pdf_google_docs_missing_secret(sc, ctx):
    ctx._cfg["sc_provider"] = "google-docs"
    ok, payload = sc.doc_generate_pdf({"html": "x"})
    assert ok is False and "missing secret" in payload


# ---------------------------------------------------------------------------
# doc_export: HITL execute-on-approve
# ---------------------------------------------------------------------------
def test_export_none_channel_files_without_human(sc, ctx):
    ok, card = sc.doc_export({"name": "self-ban", "channel": "none"})
    assert ok is True and card["filed"] is True
    assert ctx.requests == []


def test_export_notify_defers_by_default(sc, ctx):
    ok, card = sc.doc_export({"name": "self-ban", "channel": "notify",
                              "path": "/data/out/1.pdf", "bytes": 100})
    assert ok is True and card["deferred"] is True
    assert ctx.http_calls == []
    assert ctx.requests and "doc_export" in ctx.requests[0]["prompt"]


def test_approved_export_delivers_via_action_call(sc, ctx):
    handed = {}
    ctx.ac = lambda act, params: handed.update({"act": act, **params}) or {}
    ok, card = sc.doc_export({"name": "self-ban", "channel": "notify",
                              "path": "/out/1.pdf", "bytes": 100})
    ctx.approve(card["approval_id"])
    sc._hitl_tick()
    assert sc.TARELGO.ops == {}
    assert handed["act"] == "notify_send"
    assert "/out/1.pdf" in handed["text"]          # the PATH travels, not the content
    assert any(a["event"] == "export.executed" for a in ctx.audit_lines())
    events = [n for n, _ in ctx.events]
    assert "custom.tarelgo.scribe.export.pending" in events
    assert "custom.tarelgo.scribe.export.executed" in events


def test_rejected_export_never_delivers(sc, ctx):
    ok, card = sc.doc_export({"name": "doc", "channel": "courier"})
    ctx.reject(card["approval_id"])
    sc._hitl_tick()
    assert sc.TARELGO.ops == {}
    assert any(a["event"] == "deferred.rejected" and a["reason"] == "human rejected"
               for a in ctx.audit_lines())


def test_ttl_silence_rejects_export(sc, ctx):
    ok, card = sc.doc_export({"name": "doc", "channel": "notify"})
    aid = str(card["approval_id"])
    sc.TARELGO.ops[aid]["expires"] = time.time() - 5
    sc._hitl_tick()
    assert aid not in sc.TARELGO.ops
    assert any(a["event"] == "deferred.rejected" and "TTL" in a["reason"]
               for a in ctx.audit_lines())


def test_export_hitl_override_per_call(sc, ctx):
    handed = {}
    ctx.ac = lambda act, params: handed.update({"act": act}) or {}
    ok, card = sc.doc_export({"name": "doc", "channel": "notify", "hitl": False})
    assert ok is True and not card.get("deferred")
    assert ctx.requests == [] and handed["act"] == "notify_send"


def test_export_needs_name(sc):
    ok, payload = sc.doc_export({"channel": "notify"})
    assert ok is False and "params.name" in payload


def test_export_bad_channel(sc):
    ok, payload = sc.doc_export({"name": "x", "channel": "email"})
    assert ok is False and "notify, courier" in payload


# ---------------------------------------------------------------------------
# lifecycle / stamp
# ---------------------------------------------------------------------------
def test_on_load_line(sc, ctx):
    sc.on_load(ctx)
    joined = " ".join(m for _, m in ctx.logs)
    assert "bridge" in joined and "HITL ON" in joined
    assert sc.TARELGO.thread is not None
    assert sc.TARELGO.thread.name == "tarelgo-scribe-hitl"


def test_stamp(sc, ctx):
    sc.doc_fill_template({"template": "{{a}}", "vars": {"a": "1"}})
    assert all(a.get("stamp") == "tarelgo:scribe:v1" for a in ctx.audit_lines())
