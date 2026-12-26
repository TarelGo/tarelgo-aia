"""Offline tests for meetings-connect (no kernel, no network)."""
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
    return load_module(f"tarelgo_meetings_connect_test_{id(object())}")


@pytest.fixture()
def ctx():
    return FakeCtx(secrets={"zoom_token": "z-tok",
                            "google_token_meet": "g-tok",
                            "microsoft_token_meet": "ms-tok"})


def wire(mod, ctx, transport):
    mod.CTX = ctx
    mod._http_request = transport


def test_manifest_contract():
    m = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == "meetings-connect"
    assert m["api"] == ">=2.1"
    assert m["default_on"] is False and m["on_failure"] == "fail-open"
    assert {a["name"] for a in m["actions"]} == {
        "meet_providers", "meet_test", "meet_create"}
    assert set(m["permissions"]["secrets"]) == {
        "zoom_token", "google_token_meet", "microsoft_token_meet"}
    assert set(m["permissions"]["network"]) == {
        "api.zoom.us", "www.googleapis.com", "graph.microsoft.com"}
    assert "custom.meetings.refused" in (m.get("events") or [])
    for c in m["permissions"]["config"]:
        assert c.get("tip")


def test_catalog(mod, ctx):
    wire(mod, ctx, FakeTransport())
    run_ctx = {"vars": {}}
    ok, detail = mod.action_meet_providers({}, run_ctx)
    assert ok and "3 providers" in detail
    assert run_ctx["vars"]["meetings"]["providers"]["zoom"]["secret"] == \
        "zoom_token"


def test_zoom_create(mod, ctx):
    transport = FakeTransport(201, '{"id": "zm1", "join_url": "https://zoom.us/j/123"}')
    wire(mod, ctx, transport)
    run_ctx = {"vars": {}}
    ok, detail = mod.action_meet_create(
        {"provider": "zoom", "topic": "Daily", "start": "2026-12-30T09:00:00Z",
         "duration_min": 15, "timezone": "Europe/Moscow"}, run_ctx)
    assert ok and "zoom.us/j/123" in detail
    body = json.loads(transport.calls[0]["body"])
    assert body["topic"] == "Daily" and body["type"] == 2
    assert body["duration"] == 15 and body["timezone"] == "Europe/Moscow"
    assert run_ctx["vars"]["meetings"]["join_url"] == "https://zoom.us/j/123"


def test_google_meet_create_with_conference_data(mod, ctx):
    transport = FakeTransport(200,
                              '{"hangoutLink": "https://meet.google.com/abc-defg-hij"}')
    wire(mod, ctx, transport)
    run_ctx = {"vars": {}}
    ok, detail = mod.action_meet_create(
        {"provider": "google_meet", "topic": "Weekly sync",
         "start": "2026-12-30T09:00", "duration_min": 45}, run_ctx)
    assert run_ctx["vars"]["meetings"]["join_url"] == \
        "https://meet.google.com/abc-defg-hij"
    assert ok and "HTTP 200" in detail
    call = transport.calls[0]
    assert call["params"] == {"conferenceDataVersion": "1"}
    assert call["url"].startswith(
        "https://www.googleapis.com/calendar/v3/calendars/primary/events")
    body = json.loads(call["body"])
    conf = body["conferenceData"]["createRequest"]
    assert conf["conferenceSolutionKey"] == {"type": "hangoutsMeet"}
    assert mod._REQUEST_ID_RE.match(conf["requestId"])
    # end derived: 09:00 + 45 min
    assert body["end"]["dateTime"].endswith("09:45:00") or \
        body["end"]["dateTime"].endswith("T09:45")


def test_teams_create_join_url(mod, ctx):
    transport = FakeTransport(201,
                              '{"joinWebUrl": "https://teams.microsoft.com/l/meetup-join/x"}')
    wire(mod, ctx, transport)
    run_ctx = {"vars": {}}
    ok, detail = mod.action_meet_create(
        {"provider": "teams", "topic": "Retro", "start": "2026-12-30T10:00:00Z",
         "end": "2026-12-30T11:00:00Z"}, run_ctx)
    assert ok and "HTTP 201" in detail
    assert run_ctx["vars"]["meetings"]["join_url"] == \
        "https://teams.microsoft.com/l/meetup-join/x"
    body = json.loads(transport.calls[0]["body"])
    assert body["startDateTime"].endswith("Z") and body["endDateTime"].endswith("Z")


def test_validation_refusals(mod, ctx):
    transport = FakeTransport()
    wire(mod, ctx, transport)
    ok, detail = mod.action_meet_create({"provider": "zoom",
                                         "start": "2026-12-30T09:00:00Z"}, {})
    assert not ok and "topic" in detail and transport.calls == []
    ok, detail = mod.action_meet_create(
        {"provider": "zoom", "topic": "x", "start": "30/12/2026 9:00"}, {})
    assert not ok and "ISO" in detail and transport.calls == []
    ok, detail = mod.action_meet_create(
        {"provider": "teams", "topic": "x", "start": "2026-12-30T09:00:00Z",
         "end": "end-of-day"}, {})
    assert not ok and "ISO" in detail
    ok, detail = mod.action_meet_create(
        {"provider": "google_meet", "topic": "x",
         "start": "2026-12-30T09:00:00Z", "attendees": ["not-email"]}, {})
    assert not ok and "email" in detail


def test_request_id_sanitized(mod):
    rid = mod._meet_request_id("Sync/Weekly: Review!!")
    assert mod._REQUEST_ID_RE.match(rid)
    assert rid.startswith("aia-")
    rid2 = mod._meet_request_id("///")
    assert rid2.startswith("aia-")


def test_meet_test_all(mod, ctx):
    transport = FakeTransport(200, "{}")
    wire(mod, ctx, transport)
    for pid in ("zoom", "google_meet", "teams"):
        ok, detail = mod.action_meet_test({"provider": pid}, {})
        assert ok
    assert transport.calls[0]["url"] == "https://api.zoom.us/v2/users/me"
    assert transport.calls[1]["url"].endswith("users/me/settings")
    assert transport.calls[2]["url"].endswith("/v1.0/me")


def test_missing_secret_refused_and_audited(mod):
    empty = FakeCtx()
    wire(mod, empty, FakeTransport())
    ok, detail = mod.action_meet_test({"provider": "zoom"}, {})
    assert not ok and "zoom_token" in detail
    assert empty.events == [("custom.meetings.refused",
                             {"plugin": "meetings-connect"})]


def test_lifecycle_and_caps(mod):
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.MAX_TOPIC == 200
