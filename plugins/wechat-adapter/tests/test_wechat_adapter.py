"""Offline tests for the wechat-adapter (XML events + menus + quotas)."""
import hashlib
import json
import sys
import time
import types

import pytest

XML_MSG = """<xml>
<ToUserName><![CDATA[gh_bot]]></ToUserName>
<FromUserName><![CDATA[oADMIN123]]></FromUserName>
<CreateTime>1710000000</CreateTime>
<MsgType><![CDATA[text]]></MsgType>
<Content><![CDATA[hello there]]></Content>
<MsgId>1234567890</MsgId>
</xml>"""

XML_CLICK = """<xml>
<ToUserName><![CDATA[gh_bot]]></ToUserName>
<FromUserName><![CDATA[oADMIN123]]></FromUserName>
<CreateTime>1710000001</CreateTime>
<MsgType><![CDATA[event]]></MsgType>
<Event><![CDATA[CLICK]]></Event>
<EventKey><![CDATA[1]]></EventKey>
</xml>"""


def _sig(token, ts, nonce):
    # Same protocol-mandated digest the adapter must reproduce (see
    # check_signature in main.py for the SHA1 rationale).
    raw = "".join(sorted([token, ts, nonce])).encode()
    return hashlib.sha1(raw, usedforsecurity=False).hexdigest()


# ---------------------------------------------------------------------------
# Signature + bridge verification (GET echostr)
# ---------------------------------------------------------------------------
def test_signature_check(wx):
    assert wx.check_signature("tok", "1710000000", "nonce", _sig("tok", "1710000000", "nonce"))
    assert not wx.check_signature("tok", "1710000000", "nonce", "0" * 40)
    assert not wx.check_signature("", "1710000000", "nonce", _sig("", "1710000000", "nonce"))


def test_echostr_verification(wx):
    ok, echo = wx.verify_echostr({"signature": _sig("tok", "1", "n"), "timestamp": "1",
                                  "nonce": "n", "echostr": "ECHO777"}, "tok")
    assert ok and echo == "ECHO777"
    ok, _ = wx.verify_echostr({"signature": "bad", "timestamp": "1", "nonce": "n",
                               "echostr": "ECHO777"}, "tok")
    assert not ok


def test_xml_parse(wx):
    msg = wx.parse_xml_message(XML_MSG)
    assert msg["FromUserName"] == "oADMIN123"
    assert msg["MsgType"] == "text" and msg["Content"] == "hello there"
    assert wx.parse_xml_message("not xml at all <<") == {}


# ---------------------------------------------------------------------------
# access_token: two-step auth with cache (TTL 7200, refresh at 90%)
# ---------------------------------------------------------------------------
def test_token_cache(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._secrets["wx_appid"] = "wxid"
    ctx._secrets["wx_appsecret"] = "sec"
    ctx.http_responses = [{"ok": True, "status": 200,
                           "text": json.dumps({"access_token": "T1", "expires_in": 7200})}]
    tok, err = wx.get_access_token()
    assert tok == "T1" and err is None
    tok, err = wx.get_access_token()
    assert tok == "T1" and len(ctx.http_calls) == 1  # served from cache
    wx.TARELGO.token_state["expires_at"] = time.time() - 1
    ctx.http_responses = [{"ok": True, "status": 200,
                           "text": json.dumps({"access_token": "T2", "expires_in": 7200})}]
    tok, err = wx.get_access_token()
    assert tok == "T2" and len(ctx.http_calls) == 2


# ---------------------------------------------------------------------------
# message.send: 客服 text / msgmenu / template
# ---------------------------------------------------------------------------
def test_send_text_action(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._secrets["wx_appid"] = "wxid"
    ctx._secrets["wx_appsecret"] = "sec"
    ctx._cfg["wx_hitl_openid"] = "oU1"
    ok, detail = wa_or_wx_send(wx, {"to": "oU2", "text": "привет"})
    assert ok
    call = ctx.http_calls[-1]
    assert call["url"].startswith("https://api.weixin.qq.com/cgi-bin/message/custom/send?access_token=")
    body = json.loads(call["body"])
    assert body == {"touser": "oU2", "msgtype": "text", "text": {"content": "привет"}}


def wa_or_wx_send(wx, params):
    return wx.action_send(params, {})


def test_msgmenu_builder(wx):
    payload, err = wx.build_msgmenu_payload("oU1", "head", [{"id": 1, "content": "✅ Одобрить"},
                                                            {"id": 2, "content": "❌ Отклонить"}], "tail")
    assert err is None
    assert payload["msgmenu"]["list"][0]["id"] == 1
    payload, err = wx.build_msgmenu_payload("oU1", "head", [{"id": 0, "content": "x"}])
    assert payload is None and "id>0" in err
    payload, err = wx.build_msgmenu_payload("oU1", "head", [])
    assert payload is None and "items required" in err


def test_template_requires_template_id(wx):
    payload, err = wx.build_template_payload("oU1", {})
    assert payload is None and "template_id" in err
    payload, err = wx.build_template_payload("oU1", {"template_id": "TPL", "data": {"k": "v"}, "url": "http://x"})
    assert err is None and payload["data"]["k"]["value"] == "v" and payload["url"] == "http://x"


# ---------------------------------------------------------------------------
# errcode handling: 40001 refresh+retry, 45009 quota surfaces explicitly
# ---------------------------------------------------------------------------
def test_token_errorcode_triggers_refresh_retry(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._secrets["wx_appid"] = "wxid"
    ctx._secrets["wx_appsecret"] = "sec"
    ctx.http_responses = [
        {"ok": True, "status": 200, "text": json.dumps({"access_token": "OLD", "expires_in": 7200})},
        # first custom/send with OLD token -> 40001
        {"ok": True, "status": 200, "text": json.dumps({"errcode": 40001, "errmsg": "invalid credential"})},
        # forced refresh -> NEW token
        {"ok": True, "status": 200, "text": json.dumps({"access_token": "NEW", "expires_in": 7200})},
        # retry succeeds
        {"ok": True, "status": 200, "text": json.dumps({"errcode": 0})},
    ]
    data, err = wx.send_payload({"touser": "oU1", "msgtype": "text", "text": {"content": "hi"}})
    assert data and err is None
    assert "access_token=NEW" in ctx.http_calls[-1]["url"]


def test_quota_errcode_45009_surfaces(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._secrets["wx_appid"] = "wxid"
    ctx._secrets["wx_appsecret"] = "sec"
    ctx.http_responses = [
        {"ok": True, "status": 200, "text": json.dumps({"access_token": "T", "expires_in": 7200})},
        {"ok": True, "status": 200, "text": json.dumps({"errcode": 45009, "errmsg": "api freq out of limit"})},
    ]
    data, err = wx.send_payload({"touser": "oU1", "msgtype": "text", "text": {"content": "hi"}})
    assert data is None and "45009" in err
    assert any(rec["event"] == "quota.exceeded" for rec in ctx.audit_lines())


# ---------------------------------------------------------------------------
# HITL: msgmenu registry, clicks, commands, allowlist
# ---------------------------------------------------------------------------
def test_registry_register_take(wx, ctx):
    wx.TARELGO.bind(ctx)
    wx.REGISTRY.map.clear()
    wx.REGISTRY.next_id = 1
    items = wx.REGISTRY.register(42)
    assert [i["id"] for i in items] == [1, 2]
    assert wx.REGISTRY.take(1)["approval_id"] == 42
    assert wx.REGISTRY.take(1) == {}  # single-shot


def test_menu_click_resolves_verdict(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._cfg["wx_admin_openids"] = "oADMIN123"
    wx.REGISTRY.map.clear()
    wx.REGISTRY.next_id = 1
    wx.REGISTRY.register(12)
    wx._handle_message(wx.parse_xml_message(XML_CLICK))
    assert ctx.resolved == [{"id": 12, "approved": True, "by": "tarelgo:wechat:oADMIN123"}]


def test_text_command_verdict(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._cfg["wx_admin_openids"] = "oADMIN123"
    wx._handle_message(wx.parse_xml_message(XML_MSG.replace("hello there", "reject 13")))
    assert ctx.resolved == [{"id": 13, "approved": False, "by": "tarelgo:wechat:oADMIN123"}]


def test_non_allowlisted_refused(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._cfg["wx_admin_openids"] = "oOTHER"
    wx.REGISTRY.map.clear()
    wx.REGISTRY.next_id = 1
    wx.REGISTRY.register(5)
    wx._handle_message(wx.parse_xml_message(XML_CLICK))
    assert ctx.resolved == []
    assert any(rec["event"] == "verdict.refused" for rec in ctx.audit_lines())


def test_ingest_signature_fail_closed(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._secrets["wx_token"] = "tok"
    with pytest.raises(PermissionError):
        wx.on_ingest(ctx, {"query": {"timestamp": "1", "nonce": "n", "signature": "bad"},
                           "raw_text": XML_MSG, "json": None})
    assert any("rejected" in rec["event"] for rec in ctx.audit_lines())


def test_ingest_ok_stores_cache(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._secrets["wx_token"] = "tok"
    sig = _sig("tok", "1", "n")
    wx.on_ingest(ctx, {"query": {"timestamp": "1", "nonce": "n", "signature": sig},
                       "raw_text": XML_MSG, "json": None})
    assert wx.TARELGO.inbound[0]["text"] == "hello there"


# ---------------------------------------------------------------------------
# hitl.request + transport announcer + chat.read
# ---------------------------------------------------------------------------
def test_hitl_action_creates_and_announces(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._secrets["wx_appid"] = "wxid"
    ctx._secrets["wx_appsecret"] = "sec"
    ctx._cfg["wx_hitl_openid"] = "oADMIN123"
    wx.REGISTRY.map.clear()
    wx.REGISTRY.next_id = 1
    ok, detail = wx.action_hitl({"prompt": "Deploy?"}, {})
    assert ok and "#42" in detail
    last = json.loads(ctx.http_calls[-1]["body"])
    assert last["msgtype"] == "msgmenu"
    assert last["msgmenu"]["list"][0]["content"] == "✅ Одобрить"


def test_transport_announces_and_prunes(wx, ctx):
    wx.TARELGO.bind(ctx)
    ctx._secrets["wx_appid"] = "wxid"
    ctx._secrets["wx_appsecret"] = "sec"
    ctx._cfg["wx_hitl_openid"] = "oADMIN123"
    wx.REGISTRY.map.clear()
    wx.REGISTRY.next_id = 1
    ctx.pending_approvals = [{"id": 7, "prompt": "P?", "agent_name": "aiki-1",
                              "run_id": 3, "expires_at": "soon"}]
    wx._announce_pending()
    assert 7 in wx.TARELGO.seen
    ctx.pending_approvals = []
    wx._announce_pending()
    assert wx.TARELGO.seen == set()


def test_chat_read_from_cache(wx, ctx):
    wx.TARELGO.bind(ctx)
    wx._handle_message(wx.parse_xml_message(XML_MSG))
    ok, detail = wx.action_chat_read({"count": 5}, {})
    assert ok and "hello there" in detail


def test_forward_to_ingest_appends_query(wx, ctx, monkeypatch):
    calls = {}

    class Resp:
        status_code = 200

    fake = types.ModuleType("httpx")

    def post(url, content=None, headers=None, timeout=None):
        calls["url"] = url
        calls["content"] = content
        return Resp()

    fake.post = post
    monkeypatch.setitem(sys.modules, "httpx", fake)
    monkeypatch.setenv("TARELGO_BRIDGE_INGEST_URL", "https://x/ingest/wechat-adapter?key=k")
    ok, _ = wx.forward_to_ingest(b"<xml/>", {"signature": "s", "timestamp": "1", "nonce": "n"},
                                 {"content-type": "text/xml"})
    assert ok and calls["content"] == b"<xml/>"
    assert "signature=s" in calls["url"] and "nonce=n" in calls["url"]
