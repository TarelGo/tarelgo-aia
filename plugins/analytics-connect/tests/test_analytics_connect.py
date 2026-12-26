"""Offline tests for analytics-connect (no kernel, no network)."""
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
    return load_module(f"tarelgo_analytics_connect_test_{id(object())}")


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
    assert m["name"] == "analytics-connect"
    assert m["default_on"] is False and m["on_failure"] == "fail-open"
    assert {a["name"] for a in m["actions"]} == {
        "an_providers", "an_test", "an_report", "an_call"}
    assert set(m["permissions"]["secrets"]) == {
        "ga4_token", "powerbi_token", "tableau_server"}
    assert set(m["permissions"]["network"]) == {
        "analyticsdata.googleapis.com", "api.powerbi.com"}
    assert "custom.analytics.refused" in (m.get("events") or [])


def test_catalog_lists_secret_formats(mod):
    run_ctx = {"vars": {}}
    mod.CTX = FakeCtx()
    ok, detail = mod.action_an_providers({}, run_ctx)
    assert ok and "3 providers" in detail
    catalog = run_ctx["vars"]["analytics"]["providers"]
    assert catalog["ga4"]["secret"] == "ga4_token"
    assert "Dataset.Read.All" in catalog["powerbi"]["secret_format"]
    assert "server" in catalog["tableau"]["secret_format"]


def test_ga4_test_and_report(mod):
    ctx = FakeCtx(secrets={"ga4_token": "g-tok"},
                  config={"default_ga4_property": "4332542"})
    transport = FakeTransport(200,
                              '{"rows": [{"dimensionValues": [{"value":'
                              ' "Moscow"}], "metricValues": [{"value":'
                              ' "42"}]}]}')
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_an_test({"provider": "ga4"}, {})
    assert ok and "HTTP 200" in detail
    call = transport.calls[0]
    assert call["url"] == ("https://analyticsdata.googleapis.com/"
                           "v1beta/properties/4332542/metadata")
    assert call["method"] == "GET"
    assert call["headers"]["Authorization"] == "Bearer g-tok"
    ok, detail = mod.action_an_report(
        {"provider": "ga4", "dimensions": "city",
         "start_date": "2026-12-01", "end_date": "2026-12-27"}, {})
    assert ok and "1 row(s)" in detail and "Moscow" in detail
    body = json.loads(transport.calls[-1]["body"])
    assert body["dateRanges"] == [{"startDate": "2026-12-01",
                                   "endDate": "2026-12-27"}]
    assert body["metrics"] == [{"name": "activeUsers"}]
    assert body["dimensions"] == [{"name": "city"}]


def test_ga4_bad_property_and_dates(mod):
    ctx = FakeCtx(secrets={"ga4_token": "g"},
                  config={"default_ga4_property": "4332542"})
    transport = FakeTransport()
    ok, detail = run(mod, mod.action_an_report,
                     {"provider": "ga4", "property_id": "../etc"}, ctx,
                     transport)
    assert not ok and "numeric" in detail and transport.calls == []
    ok, detail = run(mod, mod.action_an_report,
                     {"provider": "ga4", "start_date": "31/12/2026"}, ctx,
                     transport)
    assert not ok and "YYYY-MM-DD" in detail and transport.calls == []
    ok, detail = run(mod, mod.action_an_report,
                     {"provider": "ga4", "start_date": "2026-12-27",
                      "end_date": "2026-12-01"}, ctx, transport)
    assert not ok and "after end_date" in detail and transport.calls == []


def test_powerbi_execute_queries(mod):
    ctx = FakeCtx(secrets={"powerbi_token": "pbi"})
    transport = FakeTransport(200,
                              '{"results": [{"tables": [{"rows": [{"r": 1}]}'
                              ']}]}')
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_an_report(
        {"provider": "powerbi",
         "dataset_id": "12345678-90AB-CDEF-1234-567890ABCDEF",
         "dax": 'EVALUATE ROW("r", 1)'}, {})
    assert ok and "1 row(s)" in detail
    call = transport.calls[0]
    assert call["url"].endswith(
        "/v1.0/myorg/datasets/12345678-90AB-CDEF-1234-567890ABCDEF/"
        "executeQueries")
    body = json.loads(call["body"])
    assert body["queries"] == [{"query": 'EVALUATE ROW("r", 1)'}]
    # bad guid refused before any call
    ok, detail = mod.action_an_report(
        {"provider": "powerbi", "dataset_id": "x;y",
         "dax": "EVALUATE"}, {})
    assert not ok and "GUID" in detail and len(transport.calls) == 1
    # missing dax refused
    ok, detail = mod.action_an_report(
        {"provider": "powerbi",
         "dataset_id": "12345678-90AB-CDEF-1234-567890ABCDEF"}, {})
    assert not ok and "dax" in detail


def test_tableau_pat_signin_and_workbooks(mod):
    class SigninThenList(FakeTransport):
        """signin answer twice (test + report sessions), then a listing"""

        def __call__(self, method, url, headers=None, params=None, body=None):
            self.calls.append({"method": method, "url": url,
                               "headers": dict(headers or {}),
                               "params": dict(params or {}), "body": body})
            if "auth/signin" in url:
                return 200, ('{"credentials": {"token": "T0K", "site": '
                             '{"id": "site-9"}}}')
            return 200, ('{"workbooks": {"workbook": ["w1"]}}'
                         .replace('"w1"', '{"name": "Sales"}'))

    ctx = FakeCtx(secrets={
        "tableau_server": json.dumps({
            "server": "https://tableau.example.com",
            "pat_name": "aia-pat", "pat_secret": "p4t"})},
        config={"tableau_site": ""})
    transport = SigninThenList()
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_an_test({"provider": "tableau"}, {})
    assert ok and "signed in" in detail
    signin = transport.calls[0]
    assert signin["url"] == "https://tableau.example.com/api/3.19/auth/signin"
    body = json.loads(signin["body"])
    assert body["credentials"]["personalAccessTokenName"] == "aia-pat"
    assert "personalAccessTokenSecret" in body["credentials"]
    assert "p4t" not in detail   # PAT never echoed


def test_tableau_server_validation(mod):
    ctx = FakeCtx(secrets={"tableau_server": json.dumps({
        "server": "http://tableau.example.com", "pat_name": "n",
        "pat_secret": "s"})})
    ok, detail = run(mod, mod.action_an_test, {"provider": "tableau"}, ctx,
                     FakeTransport())
    assert not ok and "https://" in detail
    ctx.events.clear()
    ctx2 = FakeCtx(secrets={"tableau_server": json.dumps({
        "server": "https://user:pw@tableau.example.com", "pat_name": "n",
        "pat_secret": "s"})})
    ok, detail = run(mod, mod.action_an_test, {"provider": "tableau"}, ctx2,
                     FakeTransport())
    assert not ok and "credentials" in detail


def test_generic_call(mod):
    ctx = FakeCtx(secrets={"ga4_token": "g"})
    transport = FakeTransport(200, '{"ok": true}')
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_an_call(
        {"provider": "ga4", "method": "POST",
         "path": "v1beta/properties/4332542:runReport",
         "data": {"limit": 1}}, run_ctx)
    assert ok and "HTTP 200" in detail
    assert run_ctx["vars"]["analytics"]["what"].startswith("call")
    ok, detail = mod.action_an_call({"provider": "ga4", "path": "../x"},
                                    {})
    assert not ok and "forbidden" in detail
    ok, detail = mod.action_an_call({"provider": "ga4"}, {})
    assert not ok and "'path' is required" in detail


def test_missing_secret_refused_and_audited(mod, ctx):
    ok, detail = run(mod, mod.action_an_test, {"provider": "ga4"}, ctx)
    assert not ok and "ga4_token" in detail
    assert ctx.events == [("custom.analytics.refused",
                           {"plugin": "analytics-connect"})]


def test_unknown_provider_refused(mod, ctx):
    ok, detail = run(mod, mod.action_an_test, {"provider": "mixpanel"}, ctx)
    assert not ok and "unknown provider" in detail and ctx.events


def test_token_never_in_detail(mod):
    ctx = FakeCtx(secrets={"powerbi_token": "super-secret-pbi-value"})
    transport = FakeTransport(401,
                              '{"error": "bad super-secret-pbi-value"}')
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_an_test({"provider": "powerbi"}, {})
    assert not ok
    assert transport.calls[0]["headers"]["Authorization"].endswith(
        "super-secret-pbi-value")
    assert detail.count("super-secret-pbi-value") <= 1


def test_tableau_workbooks_listing(mod):
    class SigninThenList(FakeTransport):
        def __call__(self, method, url, headers=None, params=None, body=None):
            self.calls.append({"method": method, "url": url,
                               "headers": dict(headers or {}),
                               "params": dict(params or {}), "body": body})
            if "auth/signin" in url:
                return 200, ('{"credentials": {"token": "T0K", "site": '
                             '{"id": "site-9"}}}')
            return 200, ('{"workbooks": {"workbook": ["w1"]}}'
                         .replace('"w1"', '{"name": "Sales"}'))

    ctx = FakeCtx(secrets={
        "tableau_server": json.dumps({
            "server": "https://tableau.example.com",
            "pat_name": "aia-pat", "pat_secret": "p4t"})})
    transport = SigninThenList()
    mod.CTX = ctx
    mod._http_request = transport
    run_ctx = {"vars": {}}
    ok, detail = mod.action_an_report({"provider": "tableau"}, run_ctx)
    assert ok and "1 workbook(s)" in detail and "Sales" in detail
    listing = transport.calls[-1]
    assert listing["url"].endswith("/sites/site-9/workbooks")
    assert listing["headers"]["X-Tableau-Auth"] == "T0K"
    assert run_ctx["vars"]["analytics"]["provider"] == "tableau"


def test_lifecycle_and_caps(mod):
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.TIMEOUT_S == 25.0
    assert mod.MAX_LIMIT == 100
    assert mod.MAX_RANGE_DAYS == 730
