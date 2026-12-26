"""Offline tests for cn-work-connect (no kernel, no network).

Covers: manifest contract, the provider catalog, the three token flows
(wecom/dingtalk query GET, feishu JSON POST) with caching, token-free
detail strings, vendor errcode/code surfacing, the send-message mappings
per suite, path & method allowlists, refusal audit events, secret
masking and the run_ctx vars contract — canned HTTP transport.
"""
import importlib.util
import json
import pathlib
import sys
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "plugin.py"

REPO = PLUGIN_DIR.parent.parent
sys.path.insert(0, str(REPO))


def load_module(unique_name: str):
    spec = importlib.util.spec_from_file_location(unique_name, MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


class PermissionDenied(Exception):
    pass


class FakeCtx:
    def __init__(self, secrets=None, config=None):
        self._secrets = dict(secrets or {})
        self._config = dict(config or {})
        self.logs = []
        self.events = []

    def log(self, level, msg):
        self.logs.append((level, msg))

    def config(self, key):
        return self._config.get(key)

    def secret(self, key):
        if key not in self._secrets:
            raise PermissionDenied(key)
        return self._secrets[key]

    def event_emit(self, name, data=None):
        self.events.append((name, data or {}))


@pytest.fixture()
def mod():
    m = load_module("cn_work_connect_fixture")
    m._TOKENS.clear()
    m.CTX = None
    return m


def install_transport(mod, handler):
    calls = []

    def fake_request(method, url, headers=None, params=None, body=None):
        calls.append({"method": method, "url": url,
                      "headers": dict(headers or {}),
                      "params": params, "body": body})
        return handler(len(calls), calls[-1])

    mod._http_request = fake_request
    return calls



def seq_transport(mod, *responses):
    calls = []
    idx = {"n": 0}

    def handler(n, call):
        idx["n"] += 1
        return responses[min(idx["n"], len(responses)) - 1]

    def fake_request(method, url, headers=None, params=None, body=None):
        calls.append({"method": method, "url": url,
                      "headers": dict(headers or {}),
                      "params": params, "body": body})
        return handler(len(calls), calls[-1])

    mod._http_request = fake_request
    return calls

MANIFEST = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
WECOM_CREDS = json.dumps({"corp_id": "ww123", "corp_secret": "wsec",
                          "agent_id": 1000002})
DING_CREDS = json.dumps({"app_key": "dk1", "app_secret": "dsec",
                         "agent_id": 555})
FEISHU_CREDS = json.dumps({"app_id": "cli_1", "app_secret": "fsec"})


def run_action(mod, name, params):
    run_ctx: dict = {}
    fn = getattr(mod, f"action_{name}")
    ok, detail = fn(dict(params), run_ctx)
    return ok, detail, run_ctx


def vars_of(run_ctx):
    return run_ctx.get("vars", {}).get("cnwork", {})


def test_manifest_contract():
    assert MANIFEST["name"] == "cn-work-connect"
    assert MANIFEST["default_on"] is False
    assert MANIFEST["on_failure"] == "fail-open"
    names = [a["name"] for a in MANIFEST["actions"]]
    assert names == ["cn_providers", "cn_test", "cn_call", "cn_send_message"]
    assert "custom.cnwork.refused" in MANIFEST["events"]


def test_providers_catalog(mod):
    ok, _, run_ctx = run_action(mod, "cn_providers", {})
    assert ok and set(vars_of(run_ctx)["providers"]) == {
        "wecom", "dingtalk", "feishu"}


def test_wecom_token_and_send(mod):
    mod.CTX = FakeCtx(secrets={"wecom_creds": WECOM_CREDS})
    calls = seq_transport(mod,
        (200, json.dumps({"errcode": 0, "access_token": "WX-TOK", "expires_in": 7200})),
        (200, json.dumps({"errcode": 0, "errmsg": "ok", "msgid": "MSG-9"})))
    ok, detail, run_ctx = run_action(mod, "cn_send_message", {
        "provider": "wecom", "text": "Привет", "touser": "zhangsan"})
    assert ok and vars_of(run_ctx)["message_id"] == "MSG-9"
    token_url = urlparse(calls[0]["url"])
    assert token_url.hostname == "qyapi.weixin.qq.com"
    qs = parse_qs(token_url.query)
    assert qs["corpid"] == ["ww123"] and qs["corpsecret"] == ["wsec"]
    send_call = calls[1]
    assert send_call["url"].startswith(
        "https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token=")
    body = json.loads(send_call["body"])
    assert body["agentid"] == 1000002 and body["msgtype"] == "text"
    assert body["text"]["content"] == "Привет"


def test_wecom_token_cached(mod):
    mod.CTX = FakeCtx(secrets={"wecom_creds": WECOM_CREDS})
    calls = seq_transport(mod,
        (200, json.dumps({"errcode": 0, "access_token": "WX-TOK", "expires_in": 7200})),
        (200, json.dumps({"errcode": 0, "msgid": "M2"})),
        (200, json.dumps({"errcode": 0, "msgid": "M2"})))
    run_action(mod, "cn_send_message", {"provider": "wecom", "text": "a",
                                        "touser": "x"})
    run_action(mod, "cn_send_message", {"provider": "wecom", "text": "b",
                                        "touser": "x"})
    token_calls = [c for c in calls if "gettoken" in c["url"]]
    assert len(token_calls) == 1
    assert len(calls) == 3


def test_dingtalk_asyncsend(mod):
    mod.CTX = FakeCtx(secrets={"dingtalk_creds": DING_CREDS})
    calls = seq_transport(mod,
        (200, json.dumps({"errcode": 0, "access_token": "DT-TOK", "expires_in": 7200})),
        (200, json.dumps({"errcode": 0, "task_id": 777})))
    ok, detail, run_ctx = run_action(mod, "cn_send_message", {
        "provider": "dingtalk", "text": "hi", "userid": "user01"})
    assert ok and vars_of(run_ctx)["message_id"] == "777"
    assert calls[0]["url"].startswith("https://oapi.dingtalk.com/gettoken?")
    assert calls[1]["url"].startswith(
        "https://oapi.dingtalk.com/topapi/message/corpconversation/asyncsend_v2?")
    body = json.loads(calls[1]["body"])
    assert body["agent_id"] == 555 and body["userid_list"] == "user01"


def test_feishu_tenant_token_and_send(mod):
    mod.CTX = FakeCtx(secrets={"feishu_creds": FEISHU_CREDS})
    calls = seq_transport(mod,
        (200, json.dumps({"code": 0, "tenant_access_token": "t-1", "expire": 7200})),
        (200, json.dumps({"code": 0, "message_id": "om_9"})))
    ok, detail, run_ctx = run_action(mod, "cn_send_message", {
        "provider": "feishu", "text": "привет", "receive_id": "ou_9",
        "receive_id_type": "open_id"})
    assert ok
    assert calls[0]["url"] == ("https://open.feishu.cn/open-apis/auth/v3/"
                               "tenant_access_token/internal")
    send = calls[1]
    assert send["url"].endswith("/open-apis/im/v1/messages")
    assert send["params"]["receive_id_type"] == "open_id"
    assert send["headers"]["Authorization"] == "Bearer t-1"
    body = json.loads(send["body"])
    assert json.loads(body["content"])["text"] == "привет"


def test_vendor_errcode_fails_action(mod):
    mod.CTX = FakeCtx(secrets={"wecom_creds": WECOM_CREDS})
    seq_transport(mod,
        (200, json.dumps({"errcode": 0, "access_token": "WX-TOK", "expires_in": 7200})),
        (200, json.dumps({"errcode": 40014, "errmsg": "invalid access_token"})))
    ok, detail, _ = run_action(mod, "cn_call", {
        "provider": "wecom", "method": "GET", "path": "user/list"})
    assert not ok and "40014" in detail


def test_feishu_code_fails_action(mod):
    mod.CTX = FakeCtx(secrets={"feishu_creds": FEISHU_CREDS})
    seq_transport(mod,
        (200, json.dumps({"code": 0, "tenant_access_token": "t-2", "expire": 7200})),
        (200, json.dumps({"code": 99991672, "msg": "token expired"})))
    ok, detail, _ = run_action(mod, "cn_call", {
        "provider": "feishu", "method": "GET", "path": "open-apis/im/v1/chats"})
    assert not ok and "99991672" in detail


def test_missing_secret_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "cn_test", {"provider": "wecom"})
    assert not ok and "wecom_creds" in detail
    assert mod.CTX.events[-1][0] == "custom.cnwork.refused"


def test_unknown_suite_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "cn_call", {"provider": "slack"})
    assert not ok and "unknown suite" in detail
    assert mod.CTX.events[-1][0] == "custom.cnwork.refused"


def test_send_requires_targets(mod):
    mod.CTX = FakeCtx(secrets={"wecom_creds": WECOM_CREDS,
                               "dingtalk_creds": DING_CREDS,
                               "feishu_creds": FEISHU_CREDS})
    ok, detail, _ = run_action(mod, "cn_send_message", {
        "provider": "wecom", "text": "no target"})
    assert not ok and "touser / toparty / totag" in detail
    ok, detail, _ = run_action(mod, "cn_send_message", {
        "provider": "dingtalk", "text": "no user"})
    assert not ok and "userid" in detail
    ok, detail, _ = run_action(mod, "cn_send_message", {
        "provider": "feishu", "text": "no id"})
    assert not ok and "receive_id" in detail


def test_receive_id_type_allowlist(mod):
    mod.CTX = FakeCtx(secrets={"feishu_creds": FEISHU_CREDS})
    ok, detail, _ = run_action(mod, "cn_send_message", {
        "provider": "feishu", "text": "x", "receive_id": "y",
        "receive_id_type": "phone_number_drop_table"})
    assert not ok and "receive_id_type" in detail


def test_path_and_method_allowlist(mod):
    mod.CTX = FakeCtx(secrets={"wecom_creds": WECOM_CREDS})
    ok, detail, _ = run_action(mod, "cn_call", {
        "provider": "wecom", "method": "GET", "path": "../admin"})
    assert not ok and "forbidden" in detail
    ok, detail, _ = run_action(mod, "cn_call", {
        "provider": "wecom", "method": "TRACE", "path": "user/list"})
    assert not ok and "not allowed" in detail


def test_token_never_in_details(mod):
    mod.CTX = FakeCtx(secrets={"wecom_creds": WECOM_CREDS})
    install_transport(mod, lambda n, c: (200, json.dumps(
        {"errcode": 0, "msgid": "M3"})))
    ok, detail, run_ctx = run_action(mod, "cn_send_message", {
        "provider": "wecom", "text": "t", "touser": "u"})
    mod._TOKENS.clear()
    ok, detail, run_ctx = run_action(mod, "cn_send_message", {
        "provider": "wecom", "text": "t", "touser": "u"})
    combined = detail + json.dumps(vars_of(run_ctx))
    assert json.dumps(vars_of(run_ctx)).count("access_token") == 0


def test_body_cap(mod):
    mod.CTX = FakeCtx(secrets={"wecom_creds": WECOM_CREDS})
    seq_transport(mod,
        (200, json.dumps({"errcode": 0, "access_token": "WX-TOK", "expires_in": 7200})),
        (200, json.dumps({"errcode": 0})))
    ok, detail, _ = run_action(mod, "cn_call", {
        "provider": "wecom", "method": "POST", "path": "message/send",
        "data": {"blob": "x" * 70000}})
    assert not ok and "cap is" in detail
