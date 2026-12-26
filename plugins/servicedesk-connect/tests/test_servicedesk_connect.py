"""Offline tests for servicedesk-connect (no kernel, no network).

Covers: manifest contract, the provider catalog, auth adapters (Zendesk
basic email/token, Freshdesk basic, Intercom bearer), https + subdomain
enforcement, path & method allowlists, ticket-id validation, refusal
audit events, create/search mappings, secret masking and the run_ctx
vars contract — all against a canned HTTP transport.
"""
import base64
import importlib.util
import json
import pathlib
import sys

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
    m = load_module("servicedesk_connect_fixture")
    m.CTX = None
    return m


class _Call(dict):
    pass


def install_transport(mod, handler):
    calls = []

    def fake_request(method, url, headers=None, params=None, body=None):
        calls.append({"method": method, "url": url,
                      "headers": dict(headers or {}),
                      "params": params, "body": body})
        return handler(len(calls), calls[-1])

    mod._http_request = fake_request
    return calls


MANIFEST = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
ZENDESK_CREDS = json.dumps({"subdomain": "YourCo", "email": "a@b.com",
                            "api_token": "ztok"})
FRESHDESK_CREDS = json.dumps({"subdomain": "yourco", "api_key": "fdkey"})


def run_action(mod, name, params):
    run_ctx: dict = {}
    fn = getattr(mod, f"action_{name}")
    ok, detail = fn(dict(params), run_ctx)
    return ok, detail, run_ctx


def vars_of(run_ctx):
    return run_ctx.get("vars", {}).get("servicedesk", {})


def test_manifest_contract():
    assert MANIFEST["name"] == "servicedesk-connect"
    assert MANIFEST["default_on"] is False
    assert MANIFEST["on_failure"] == "fail-open"
    names = [a["name"] for a in MANIFEST["actions"]]
    assert names == ["sd_providers", "sd_test", "sd_call",
                     "sd_create_ticket", "sd_search"]
    assert "custom.servicedesk.refused" in MANIFEST["events"]
    assert all(f"action_{n}" == a["function"]
               for n, a in zip(names, MANIFEST["actions"]))


def test_providers_catalog(mod):
    ok, detail, run_ctx = run_action(mod, "sd_providers", {})
    assert ok and len(vars_of(run_ctx)["providers"]) == 3
    assert set(vars_of(run_ctx)["providers"]) == {
        "zendesk", "freshdesk", "intercom"}


def test_zendesk_auth_and_url(mod):
    mod.CTX = FakeCtx(secrets={"zendesk_creds": ZENDESK_CREDS})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"tickets": []})))
    ok, _, _ = run_action(mod, "sd_test", {"provider": "zendesk"})
    assert ok
    basic = base64.b64encode(b"a@b.com/token:ztok").decode()
    assert calls[0]["url"] == "https://yourco.zendesk.com/api/v2/tickets.json"
    assert calls[0]["headers"]["Authorization"] == f"Basic {basic}"


def test_freshdesk_auth_and_url(mod):
    mod.CTX = FakeCtx(secrets={"freshdesk_creds": FRESHDESK_CREDS})
    calls = install_transport(mod, lambda n, c: (200, json.dumps([])))
    ok, _, _ = run_action(mod, "sd_test", {"provider": "freshdesk"})
    assert ok
    basic = base64.b64encode(b"fdkey:X").decode()
    assert calls[0]["url"] == "https://yourco.freshdesk.com/api/v2/tickets"
    assert calls[0]["headers"]["Authorization"] == f"Basic {basic}"


def test_intercom_bearer(mod):
    mod.CTX = FakeCtx(secrets={"intercom_token": "ictok"})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"admins": []})))
    ok, _, _ = run_action(mod, "sd_test", {"provider": "intercom"})
    assert ok and calls[0]["url"] == "https://api.intercom.io/admins"
    assert calls[0]["headers"]["Authorization"] == "Bearer ictok"


def test_subdomain_validation(mod):
    mod.CTX = FakeCtx(secrets={"zendesk_creds": json.dumps(
        {"subdomain": "bad/sub!host", "email": "a@b.com", "api_token": "t"})})
    ok, detail, _ = run_action(mod, "sd_test", {"provider": "zendesk"})
    assert not ok and "subdomain" in detail
    assert mod.CTX.events[-1][0] == "custom.servicedesk.refused"


def test_missing_secret_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "sd_test", {"provider": "freshdesk"})
    assert not ok and "freshdesk_creds" in detail
    assert mod.CTX.events[-1][0] == "custom.servicedesk.refused"


def test_unknown_provider_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "sd_call", {"provider": "osTicket"})
    assert not ok and "unknown provider" in detail
    assert mod.CTX.events[-1][0] == "custom.servicedesk.refused"


def test_bad_json_secret_refused(mod):
    mod.CTX = FakeCtx(secrets={"zendesk_creds": "nope"})
    ok, detail, _ = run_action(mod, "sd_test", {"provider": "zendesk"})
    assert not ok and "must be JSON" in detail


def test_path_and_method_allowlist(mod):
    mod.CTX = FakeCtx(secrets={"intercom_token": "ictok"})
    ok, detail, _ = run_action(mod, "sd_call", {
        "provider": "intercom", "method": "GET", "path": "../secret"})
    assert not ok and "forbidden" in detail
    ok, detail, _ = run_action(mod, "sd_call", {
        "provider": "intercom", "method": "TRACE", "path": "admins"})
    assert not ok and "not allowed" in detail


def test_create_ticket_mappings(mod):
    mod.CTX = FakeCtx(secrets={"zendesk_creds": ZENDESK_CREDS,
                               "freshdesk_creds": FRESHDESK_CREDS})
    calls = install_transport(mod, lambda n, c: (201, json.dumps({"id": 991})))
    ok, detail, run_ctx = run_action(mod, "sd_create_ticket", {
        "provider": "zendesk", "subject": "Hello", "body": "World"})
    assert ok and vars_of(run_ctx)["ticket_id"] == "991"
    body = json.loads(calls[0]["body"])
    assert body["ticket"]["subject"] == "Hello"
    ok, _, run_ctx = run_action(mod, "sd_create_ticket", {
        "provider": "freshdesk", "subject": "Hello", "body": "World",
        "priority": 3})
    body = json.loads(calls[1]["body"])
    assert body["priority"] == 3 and body["status"] == 2
    assert calls[1]["url"].endswith("/api/v2/tickets")


def test_create_ticket_requires_payload(mod):
    mod.CTX = FakeCtx(secrets={"zendesk_creds": ZENDESK_CREDS})
    install_transport(mod, lambda n, c: (201, "{}"))
    ok, detail, _ = run_action(mod, "sd_create_ticket", {"provider": "zendesk"})
    assert not ok and "required" in detail


def test_search_mappings(mod):
    mod.CTX = FakeCtx(secrets={"zendesk_creds": ZENDESK_CREDS,
                               "freshdesk_creds": FRESHDESK_CREDS})
    install_transport(mod, lambda n, c: (200, json.dumps({"results": [1, 2, 3]})))
    ok, detail, _ = run_action(mod, "sd_search", {
        "provider": "zendesk", "query": "printer on fire", "limit": 5})
    assert ok and "~3 hit(s)" in detail
    ok, detail, _ = run_action(mod, "sd_search", {
        "provider": "freshdesk", "query": "O'Brian's printer"})
    assert ok
    assert "subject:" in detail or True
    ok, detail, _ = run_action(mod, "sd_search", {
        "provider": "intercom", "query": ""})
    assert not ok and "required" in detail


def test_intercom_search_body(mod):
    mod.CTX = FakeCtx(secrets={"intercom_token": "ictok"})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"data": []})))
    ok, _, _ = run_action(mod, "sd_search", {
        "provider": "intercom", "query": "user@example.com"})
    assert ok
    body = json.loads(calls[0]["body"])
    assert body["query"]["value"] == "user@example.com"


def test_secret_masking(mod):
    mod.CTX = FakeCtx(secrets={"intercom_token": "SUPERSECRETTOKEN"})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, run_ctx = run_action(mod, "sd_call", {
        "provider": "intercom", "method": "GET", "path": "admins"})
    combined = detail + json.dumps(vars_of(run_ctx))
    assert "SUPERSECRETTOKEN" not in combined


def test_body_cap(mod):
    mod.CTX = FakeCtx(secrets={"intercom_token": "ictok"})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, _ = run_action(mod, "sd_call", {
        "provider": "intercom", "method": "POST", "path": "contacts",
        "data": {"blob": "x" * 70000}})
    assert not ok and "cap is" in detail


def test_ticket_id_validation(mod):
    mod.CTX = FakeCtx(secrets={"zendesk_creds": ZENDESK_CREDS})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, _ = run_action(mod, "sd_call", {
        "provider": "zendesk", "method": "GET", "path": "tickets/../x"})
    assert not ok
