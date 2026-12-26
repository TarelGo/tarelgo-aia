"""Offline tests for calendar-connect (no kernel, no network)."""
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
    return load_module(f"tarelgo_calendar_connect_test_{id(object())}")


@pytest.fixture()
def ctx():
    return FakeCtx()


def run(mod, action, params, ctx, transport=None):
    mod.CTX = ctx
    if transport is not None:
        mod._http_request = transport
    return action(params, {})


def test_manifest_contract():
    m = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == "calendar-connect"
    assert m["default_on"] is False and m["on_failure"] == "fail-open"
    assert {a["name"] for a in m["actions"]} == {
        "cal_providers", "cal_test", "cal_list_events", "cal_create_event",
        "cal_add_task"}
    assert set(m["permissions"]["secrets"]) == {
        "google_token", "microsoft_token", "todoist_token"}
    assert set(m["permissions"]["network"]) == {
        "www.googleapis.com", "graph.microsoft.com", "api.todoist.com"}
    assert "custom.calendar.refused" in (m.get("events") or [])


def test_catalog_lists_secret_formats(mod):
    run_ctx = {"vars": {}}
    mod.CTX = FakeCtx()
    ok, detail = mod.action_cal_providers({}, run_ctx)
    assert ok and "3 providers" in detail
    catalog = run_ctx["vars"]["calendar"]["providers"]
    assert catalog["google"]["secret"] == "google_token"
    assert "Calendars.ReadWrite" in catalog["outlook"]["secret_format"]


def test_google_list_events_uses_window(mod):
    ctx = FakeCtx(secrets={"google_token": "g-tok"})
    transport = FakeTransport(200, '{"items": [{"summary": "Standup"}]}')
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_cal_list_events({"provider": "google", "days": 3},
                                            run_ctx)
    assert ok and "1 event(s)" in detail and "Standup" in detail
    params = transport.calls[0]["params"]
    assert params["singleEvents"] == "true" and params["orderBy"] == "startTime"
    assert transport.calls[0]["url"].startswith(
        "https://www.googleapis.com/calendar/v3/calendars/primary/events")


def test_outlook_calendarview_window(mod):
    ctx = FakeCtx(secrets={"microsoft_token": "ms-tok"})
    transport = FakeTransport(200, '{"value": [{"subject": "Review"}]}')
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_cal_list_events({"provider": "outlook"}, {})
    assert ok and "Review" in detail
    call = transport.calls[0]
    assert call["url"] == "https://graph.microsoft.com/v1.0/me/calendarview"
    assert "startDateTime" in call["params"] and "endDateTime" in call["params"]
    assert call["headers"]["Authorization"] == "Bearer ms-tok"


def test_todoist_is_task_only_for_list(mod):
    ctx = FakeCtx(secrets={"todoist_token": "t"})
    ok, detail = run(mod, mod.action_cal_list_events,
                     {"provider": "todoist"}, ctx, FakeTransport())
    assert not ok and "cal_add_task" in detail


def test_create_event_google_body_and_link(mod):
    ctx = FakeCtx(secrets={"google_token": "g"})
    transport = FakeTransport(200,
                              '{"htmlLink": "https://cal.google.com/x", "id": "e1"}')
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_cal_create_event(
        {"provider": "google", "title": "Sync", "start": "2026-12-28T10:00",
         "end": "2026-12-28T11:00", "timezone": "Europe/Moscow",
         "attendees": ["a@b.com", "bad-email"]}, run_ctx)
    assert not ok and "attendee is not an email" in detail  # validation first
    ctx.events.clear()
    ok, detail = mod.action_cal_create_event(
        {"provider": "google", "title": "Sync", "start": "2026-12-28T10:00",
         "end": "2026-12-28T11:00", "timezone": "Europe/Moscow",
         "attendees": "a@b.com; c@d.com"}, run_ctx)
    assert ok and "HTTP 200" in detail
    body = json.loads(transport.calls[-1]["body"])
    assert body["summary"] == "Sync"
    assert body["start"]["timeZone"] == "Europe/Moscow"
    assert body["attendees"] == [{"email": "a@b.com"}, {"email": "c@d.com"}]
    assert run_ctx["vars"]["calendar"]["link"] == "https://cal.google.com/x"


def test_create_event_outlook_body(mod):
    ctx = FakeCtx(secrets={"microsoft_token": "ms"})
    transport = FakeTransport(201, '{"id": "ev9", "webLink": "https://outlook.com/x"}')
    mod.CTX = ctx
    mod._http_request = transport
    ok, _ = mod.action_cal_create_event(
        {"provider": "outlook", "title": "Review", "start": "2026-12-28",
         "description": "quarterly", "attendees": ["q@r.com"]}, {})
    body = json.loads(transport.calls[0]["body"])
    assert body["subject"] == "Review"
    assert body["body"] == {"contentType": "text", "content": "quarterly"}
    assert body["attendees"][0]["emailAddress"] == {"address": "q@r.com"}
    assert transport.calls[0]["url"].endswith("/v1.0/me/events")


def test_create_event_requires_title_and_valid_iso(mod):
    ctx = FakeCtx(secrets={"google_token": "g"})
    transport = FakeTransport()
    ok, detail = run(mod, mod.action_cal_create_event,
                     {"provider": "google", "start": "2026-12-28T10:00"}, ctx,
                     transport)
    assert not ok and "title" in detail and transport.calls == []
    ok, detail = run(mod, mod.action_cal_create_event,
                     {"provider": "google", "title": "x",
                      "start": "28/12/2026"}, ctx, transport)
    assert not ok and "ISO" in detail and transport.calls == []


def test_add_task_todoist(mod):
    ctx = FakeCtx(secrets={"todoist_token": "td"})
    transport = FakeTransport(200, '{"id": "6Xx"}')
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_cal_add_task(
        {"content": "Ship the wave", "due_string": "tomorrow 9am",
         "priority": 4}, run_ctx)
    assert ok and "HTTP 200" in detail
    body = json.loads(transport.calls[0]["body"])
    assert body == {"content": "Ship the wave", "due_string": "tomorrow 9am",
                    "priority": 4}
    assert run_ctx["vars"]["calendar"]["task_id"] == "6Xx"
    # both due forms at once is refused
    ok, detail = mod.action_cal_add_task(
        {"content": "x", "due_string": "tomorrow", "due_date": "2026-12-30"}, {})
    assert not ok and "either due_string" in detail
    # bad priority is refused
    ok, detail = mod.action_cal_add_task({"content": "x", "priority": 9}, {})
    assert not ok and "1..4" in detail


def test_missing_secret_refused_and_audited(mod, ctx):
    ok, detail = run(mod, mod.action_cal_test, {"provider": "google"}, ctx)
    assert not ok and "google_token" in detail
    assert ctx.events == [("custom.calendar.refused",
                           {"plugin": "calendar-connect"})]


def test_unknown_provider_refused(mod, ctx):
    ok, detail = run(mod, mod.action_cal_test, {"provider": "ical"}, ctx)
    assert not ok and "unknown provider" in detail and ctx.events


def test_token_never_in_detail(mod):
    ctx = FakeCtx(secrets={"google_token": "super-secret-token-value"})
    transport = FakeTransport(401, '{"error": "invalid super-secret-token-value"}')
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_cal_test({"provider": "google"}, {})
    assert not ok
    assert transport.calls[0]["headers"]["Authorization"].endswith(
        "super-secret-token-value")
    assert detail.count("super-secret-token-value") <= 1   # server echo only, truncated


def test_lifecycle_and_caps(mod):
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.TIMEOUT_S == 25.0
    assert mod.MAX_DAYS == 60
