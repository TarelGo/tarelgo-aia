"""Offline tests for chat-connect (no kernel, no network)."""
import base64
import importlib.util
import json
import pathlib
import sys

import pytest
import yaml

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "plugin.py"
sys.path.insert(0, PLUGIN_DIR.parent.parent)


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


class FakeTransport:
    def __init__(self, status=200, text="{}"):
        self.status = status
        self.text = text
        self.calls = []

    def __call__(self, method, url, headers=None, params=None, body=None):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers or {}),
                           "params": dict(params or {}),
                           "body": body})
        return self.status, self.text


@pytest.fixture()
def mod():
    return load_module(f"tarelgo_chat_connect_test_{id(object())}")


@pytest.fixture()
def ctx():
    return FakeCtx(secrets={"microsoft_token": "ms-test",
                            "google_token_gmail": "g-test"})


def wire(mod, ctx, transport):
    mod.CTX = ctx
    mod._http_request = transport


def test_manifest_contract():
    m = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == "chat-connect"
    assert m["default_on"] is False and m["on_failure"] == "fail-open"
    assert {a["name"] for a in m["actions"]} == {
        "chat_providers", "chat_test", "chat_post_message", "chat_send_mail"}
    assert set(m["permissions"]["secrets"]) == {
        "microsoft_token", "google_token_gmail"}
    assert set(m["permissions"]["network"]) == {
        "graph.microsoft.com", "gmail.googleapis.com"}
    assert "custom.chat.refused" in (m.get("events") or [])


def test_catalog(mod):
    run_ctx = {"vars": {}}
    mod.CTX = FakeCtx()
    ok, detail = mod.action_chat_providers({}, run_ctx)
    assert ok and "2 providers" in detail
    assert run_ctx["vars"]["chat"]["providers"]["teams"]["secret"] == "microsoft_token"
    assert "slack" not in run_ctx["vars"]["chat"]["providers"]


def test_teams_post_message(mod, ctx):
    transport = FakeTransport(201, '{"id": "msg-42"}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_chat_post_message(
        {"provider": "teams", "team_id": "team-1", "channel_id": "ch-1",
         "text": "hi"}, {})
    assert ok and "message ref msg-42" in detail
    call = transport.calls[0]
    assert call["url"] == \
        "https://graph.microsoft.com/v1.0/teams/team-1/channels/ch-1/messages"
    body = json.loads(call["body"])
    assert body == {"body": {"contentType": "text", "content": "hi"}}


def test_teams_ids_validated(mod, ctx):
    transport = FakeTransport()
    wire(mod, ctx, transport)
    ok, detail = mod.action_chat_post_message(
        {"provider": "teams", "team_id": "../x", "channel_id": "ch-1",
         "text": "hi"}, {})
    assert not ok and "malformed" in detail and transport.calls == []


def test_gmail_send_mail_mime(mod, ctx):
    transport = FakeTransport(200, '{"id": "gmsg-1"}')
    wire(mod, ctx, transport)
    run_ctx = {"vars": {}}
    ok, detail = mod.action_chat_send_mail(
        {"to": "a@b.com", "subject": "Wave report", "text": "all green"},
        run_ctx)
    assert ok and "gmsg-1" in detail
    call = transport.calls[0]
    assert call["url"] == "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"
    raw_b64 = json.loads(call["body"])["raw"]
    raw = base64.urlsafe_b64decode(raw_b64)
    assert b"Subject: Wave report" in raw
    assert b"all green" in raw
    assert b"To: a@b.com" in raw
    assert run_ctx["vars"]["chat"]["message_id"] == "gmsg-1"


def test_gmail_header_injection_refused(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_chat_send_mail(
        {"to": "a@b.com", "subject": "x\nBcc: victim@evil.com", "text": "y"}, {})
    assert not ok and "newlines" in detail


def test_gmail_recipients_validated(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_chat_send_mail(
        {"to": "not-an-email", "subject": "s", "text": "t"}, {})
    assert not ok and "email address" in detail
    ok, detail = mod.action_chat_send_mail(
        {"to": "a@b.com", "cc": ["bad"], "subject": "s", "text": "t"}, {})
    assert not ok and "cc" in detail


def test_gmail_from_uses_config_default(mod, ctx):
    ctx = FakeCtx(secrets={"google_token_gmail": "g"}, config={"default_from": "bot@corp.com"})
    transport = FakeTransport(200, '{"id": "m"}')
    wire(mod, ctx, transport)
    ok, _ = mod.action_chat_send_mail(
        {"to": "a@b.com", "subject": "s", "text": "t"}, {})
    raw = base64.urlsafe_b64decode(json.loads(transport.calls[0]["body"])["raw"])
    assert b"From: bot@corp.com" in raw


def test_chat_test_providers(mod, ctx):
    transport = FakeTransport(200, "{}")
    wire(mod, ctx, transport)
    ok, detail = mod.action_chat_test({"provider": "teams"}, {})
    assert ok and transport.calls[-1]["url"].endswith("/v1.0/me")
    ok, detail = mod.action_chat_test({"provider": "gmail"}, {})
    assert ok and "profile" in transport.calls[-1]["url"]


def test_missing_secret_refused_and_audited(mod):
    empty = FakeCtx()
    wire(mod, empty, FakeTransport())
    ok, detail = mod.action_chat_test({"provider": "teams"}, {})
    assert not ok and "microsoft_token" in detail
    assert empty.events == [("custom.chat.refused", {"plugin": "chat-connect"})]


def test_unknown_provider_and_slack_redirect(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_chat_test({"provider": "irc"}, {})
    assert not ok and "unknown provider" in detail
    ok, detail = mod.action_chat_post_message(
        {"provider": "slack", "team_id": "t", "channel_id": "c", "text": "x"},
        {})
    assert not ok and "slack-adapter" in detail


def test_text_required_and_capped(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_chat_post_message({"provider": "teams",
                                               "team_id": "t",
                                               "channel_id": "c"}, {})
    assert not ok and "'text' is required" in detail
    ok, detail = mod.action_chat_post_message(
        {"provider": "teams", "team_id": "t", "channel_id": "c",
         "text": "x" * 40001}, {})
    assert not ok and "cap" in detail


def test_lifecycle_and_caps(mod):
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.MAX_MESSAGE_CHARS == 40000
