"""Offline tests for projects-connect (no kernel, no network).

Covers: manifest contract, the provider catalog, auth adapters (Jira
basic, Asana/Monday bearer), https + bare-host site enforcement, the
Monday GraphQL-only rule + typed variables, path & method allowlists,
gid validation, refusal audit events, create/search mappings, secret
masking and the run_ctx vars contract — canned HTTP transport.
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
    m = load_module("projects_connect_fixture")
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


MANIFEST = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
JIRA_CREDS = json.dumps({"site": "YourCo.Atlassian.NET", "email": "a@b.com",
                         "api_token": "jtok"})


def run_action(mod, name, params):
    run_ctx: dict = {}
    fn = getattr(mod, f"action_{name}")
    ok, detail = fn(dict(params), run_ctx)
    return ok, detail, run_ctx


def vars_of(run_ctx):
    return run_ctx.get("vars", {}).get("projects", {})


def test_manifest_contract():
    assert MANIFEST["name"] == "projects-connect"
    assert MANIFEST["default_on"] is False
    assert MANIFEST["on_failure"] == "fail-open"
    names = [a["name"] for a in MANIFEST["actions"]]
    assert names == ["pr_providers", "pr_test", "pr_call",
                     "pr_create_item", "pr_search"]
    assert "custom.projects.refused" in MANIFEST["events"]


def test_providers_catalog(mod):
    ok, _, run_ctx = run_action(mod, "pr_providers", {})
    assert ok and set(vars_of(run_ctx)["providers"]) == {
        "jira", "asana", "monday"}


def test_jira_auth_and_url(mod):
    mod.CTX = FakeCtx(secrets={"jira_creds": JIRA_CREDS})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"name": "me"})))
    ok, _, _ = run_action(mod, "pr_test", {"provider": "jira"})
    assert ok
    basic = base64.b64encode(b"a@b.com:jtok").decode()
    assert calls[0]["url"] == "https://yourco.atlassian.net/rest/api/3/myself"
    assert calls[0]["headers"]["Authorization"] == f"Basic {basic}"


def test_asana_bearer(mod):
    mod.CTX = FakeCtx(secrets={"asana_token": "atok"})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"gid": "1"})))
    ok, _, _ = run_action(mod, "pr_test", {"provider": "asana"})
    assert ok and calls[0]["url"] == "https://app.asana.com/api/1.1/users/me"
    assert calls[0]["headers"]["Authorization"] == "Bearer atok"


def test_monday_graphql_only(mod):
    mod.CTX = FakeCtx(secrets={"monday_token": "mtok"})
    ok, detail, _ = run_action(mod, "pr_call", {
        "provider": "monday", "method": "POST", "path": "boards/1"})
    assert not ok and "GraphQL" in detail
    calls = install_transport(mod, lambda n, c: (200, json.dumps(
        {"data": {"me": {"name": "tarelgo"}}})))
    ok, _, _ = run_action(mod, "pr_test", {"provider": "monday"})
    assert ok and calls[0]["url"] == "https://api.monday.com/v2"
    body = json.loads(calls[0]["body"])
    assert body["query"].startswith("query")


def test_jira_site_validation(mod):
    mod.CTX = FakeCtx(secrets={"jira_creds": json.dumps(
        {"site": "https://evil.com/x", "email": "a@b.com", "api_token": "t"})})
    ok, detail, _ = run_action(mod, "pr_test", {"provider": "jira"})
    assert not ok and "bare host" in detail
    assert mod.CTX.events[-1][0] == "custom.projects.refused"


def test_missing_secret_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "pr_test", {"provider": "jira"})
    assert not ok and "jira_creds" in detail


def test_unknown_provider_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "pr_call", {"provider": "clickup"})
    assert not ok and "unknown provider" in detail
    assert mod.CTX.events[-1][0] == "custom.projects.refused"


def test_create_item_jira(mod):
    mod.CTX = FakeCtx(secrets={"jira_creds": JIRA_CREDS})
    calls = install_transport(mod, lambda n, c: (201, json.dumps({"key": "AIA-9"})))
    ok, detail, run_ctx = run_action(mod, "pr_create_item", {
        "provider": "jira", "title": "Ship it", "project": "AIA"})
    assert ok and vars_of(run_ctx)["item_id"] == "AIA-9"
    body = json.loads(calls[0]["body"])
    assert body["fields"]["project"]["key"] == "AIA"
    assert body["fields"]["issuetype"]["name"] == "Task"


def test_create_item_asana_requires_project(mod):
    mod.CTX = FakeCtx(secrets={"asana_token": "atok"})
    ok, detail, _ = run_action(mod, "pr_create_item", {
        "provider": "asana", "title": "T"})
    assert not ok and "projects" in detail
    install_transport(mod, lambda n, c: (201, json.dumps({"data": {"gid": "77"}})))
    ok, _, run_ctx = run_action(mod, "pr_create_item", {
        "provider": "asana", "title": "T", "projects": ["123"]})
    assert ok and vars_of(run_ctx)["item_id"] == "77"


def test_create_item_monday_variables(mod):
    mod.CTX = FakeCtx(secrets={"monday_token": "mtok"})
    calls = install_transport(mod, lambda n, c: (200, json.dumps(
        {"data": {"create_item": {"id": "987"}}})))
    ok, _, run_ctx = run_action(mod, "pr_create_item", {
        "provider": "monday", "title": 'Nasty "title" }{',
        "board_id": "555", "group_id": "g1"})
    assert ok and vars_of(run_ctx)["item_id"] == "987"
    body = json.loads(calls[0]["body"])
    assert body["variables"]["board_id"] == "555"
    assert body["variables"]["item_name"] == 'Nasty "title" }{'
    assert '"title"' not in body["query"]   # nothing interpolated


def test_search_mappings(mod):
    mod.CTX = FakeCtx(secrets={"jira_creds": JIRA_CREDS,
                               "asana_token": "atok"})
    install_transport(mod, lambda n, c: (200, json.dumps({"issues": [1, 2]})))
    ok, detail, _ = run_action(mod, "pr_search", {
        "provider": "jira", "query": "project = AIA ORDER BY created DESC"})
    assert ok and "~2 hit(s)" in detail
    calls = install_transport(mod, lambda n, c: (200, json.dumps([])))
    ok, detail, _ = run_action(mod, "pr_search", {
        "provider": "asana", "query": "connector", "workspace": "42"})
    assert ok and calls[0]["url"].endswith("/tasks/search")
    ok, detail, _ = run_action(mod, "pr_search", {"provider": "jira", "query": ""})
    assert not ok and "required" in detail


def test_secret_masking(mod):
    mod.CTX = FakeCtx(secrets={"asana_token": "LONGSECRET"})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, run_ctx = run_action(mod, "pr_call", {
        "provider": "asana", "method": "GET", "path": "users/me"})
    combined = detail + json.dumps(vars_of(run_ctx))
    assert "LONGSECRET" not in combined


def test_path_allowlist(mod):
    mod.CTX = FakeCtx(secrets={"asana_token": "atok"})
    ok, detail, _ = run_action(mod, "pr_call", {
        "provider": "asana", "method": "GET", "path": "../../admin"})
    assert not ok and "forbidden" in detail
