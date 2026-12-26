"""Offline tests for collab-connect (no kernel, no network)."""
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
    return load_module(f"tarelgo_collab_connect_test_{id(object())}")


@pytest.fixture()
def ctx():
    return FakeCtx(secrets={"trello_creds": json.dumps(
                                {"key": "testkey123", "token": "testtoken123"}),
                            "notion_token": "ntn_testtoken",
                            "miro_token": "miro-test"})


def wire(mod, ctx, transport):
    mod.CTX = ctx
    mod._http_request = transport


def test_manifest_contract():
    m = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == "collab-connect"
    assert m["api"] == ">=2.1"
    assert m["default_on"] is False and m["on_failure"] == "fail-open"
    assert {a["name"] for a in m["actions"]} == {
        "collab_providers", "collab_test", "collab_call",
        "collab_create_item", "collab_search"}
    assert set(m["permissions"]["secrets"]) == {
        "trello_creds", "notion_token", "miro_token"}
    assert set(m["permissions"]["network"]) == {
        "api.trello.com", "api.notion.com", "api.miro.com"}
    assert "custom.collab.refused" in (m.get("events") or [])
    for c in m["permissions"]["config"]:
        assert c.get("tip")


def test_catalog(mod, ctx):
    wire(mod, ctx, FakeTransport())
    run_ctx = {"vars": {}}
    ok, detail = mod.action_collab_providers({}, run_ctx)
    assert ok and "3 providers" in detail
    assert run_ctx["vars"]["collab"]["providers"]["trello"]["secret"] == \
        "trello_creds"


def test_trello_auth_in_query_never_in_url_echo(mod, ctx):
    transport = FakeTransport(200, '{"id": "me1"}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_collab_test({"provider": "trello"}, {})
    assert ok
    call = transport.calls[0]
    assert call["params"]["key"] == "testkey123"
    assert call["params"]["token"] == "testtoken123"
    # the credentials never surface in the detail even on errors
    transport2 = FakeTransport(401, '{"error": "bad token"}')
    wire(mod, ctx, transport2)
    ok2, detail2 = mod.action_collab_test({"provider": "trello"}, {})
    assert not ok2 and "testtoken123" not in detail2


def test_notion_version_header(mod, ctx):
    transport = FakeTransport(200, '{"results": []}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_collab_test({"provider": "notion"}, {})
    assert ok
    headers = transport.calls[0]["headers"]
    assert headers["Notion-Version"] == "2022-06-11"
    assert headers["Authorization"] == "Bearer ntn_testtoken"
    assert json.loads(transport.calls[0]["body"]) == {"page_size": 1}
    # a broken version override is refused
    ctx2 = FakeCtx(secrets={"notion_token": "t"},
                   config={"notion_version": "v2-latest"})
    wire(mod, ctx2, FakeTransport())
    ok2, detail2 = mod.action_collab_test({"provider": "notion"}, {})
    assert not ok2 and "YYYY-MM-DD" in detail2


def test_miro_test_boards_list(mod, ctx):
    transport = FakeTransport(200, '{"data": []}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_collab_test({"provider": "miro"}, {})
    assert ok and transport.calls[0]["params"]["limit"] == "1"


def test_trello_create_card(mod, ctx):
    transport = FakeTransport(200, '{"id": "card9", "name": "x"}')
    wire(mod, ctx, transport)
    run_ctx = {"vars": {}}
    ok, detail = mod.action_collab_create_item(
        {"provider": "trello", "id_list": "listid1234", "text": "Deploy",
         "desc": "full run"}, run_ctx)
    assert ok and "item id card9" in detail
    params = transport.calls[0]["params"]
    assert params["idList"] == "listid1234"
    assert params["name"] == "Deploy"
    assert params["key"] == "testkey123"
    assert run_ctx["vars"]["collab"]["item_id"] == "card9"


def test_notion_create_page(mod, ctx):
    transport = FakeTransport(200, '{"id": "page-123"}')
    wire(mod, ctx, transport)
    run_ctx = {"vars": {}}
    ok, detail = mod.action_collab_create_item(
        {"provider": "notion", "parent_id": "db12345678",
         "text": "Notes body", "as_page_content": True,
         "properties": {"title": {"title": []}}}, run_ctx)
    assert ok
    body = json.loads(transport.calls[0]["body"])
    assert body["parent"] == {"page_id": "db12345678"}
    assert body["children"][0]["type"] == "paragraph"
    assert run_ctx["vars"]["collab"]["item_id"] == "page-123"


def test_miro_create_sticky_position_clamped(mod, ctx):
    transport = FakeTransport(201, '{"id": "st5"}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_collab_create_item(
        {"provider": "miro", "board_id": "board12345",
         "text": "Idea", "position": {"x": 999999, "y": "junk", "z": 3}}, {})
    assert ok
    body = json.loads(transport.calls[0]["body"])
    assert body["position"] == {"x": 0, "y": 0}   # junk/clamped -> 0
    assert body["data"]["content"] == "Idea"


def test_create_item_validations(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_collab_create_item(
        {"provider": "trello", "text": "x"}, {})          # no id_list
    assert not ok and "id_list" in detail
    ok, detail = mod.action_collab_create_item(
        {"provider": "miro", "text": "x"}, {})            # no board_id
    assert not ok and "board_id" in detail
    ok, detail = mod.action_collab_create_item(
        {"provider": "notion", "parent_id": "x", "text": ""}, {})
    assert not ok and "'text' is required" in detail
    ok, detail = mod.action_collab_create_item(
        {"provider": "trello", "id_list": "bad!id", "text": "x"}, {})
    assert not ok and "malformed" in detail


def test_search_providers(mod, ctx):
    transport = FakeTransport(200, '{"cards": []}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_collab_search(
        {"provider": "trello", "query": "wave"}, {})
    assert ok and "~0 hit(s)" in detail
    assert transport.calls[0]["params"]["query"] == "wave"
    ok, detail = mod.action_collab_search(
        {"provider": "notion", "query": "wave"}, {})
    assert ok and json.loads(transport.calls[-1]["body"])["query"] == "wave"
    transport2 = FakeTransport(200, '{"data": []}')
    wire(mod, ctx, transport2)
    ok, detail = mod.action_collab_search(
        {"provider": "miro", "query": "idea", "board_id": "board12345"}, {})
    assert ok and "boards/board12345/items" in transport2.calls[0]["url"]


def test_search_empty_query_refused(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_collab_search({"provider": "trello",
                                           "query": " "}, {})
    assert not ok and "'query' is required" in detail


def test_call_path_validation(mod, ctx):
    wire(mod, ctx, FakeTransport())
    for params in ({"provider": "notion", "method": "GET", "path": "../x"},
                   {"provider": "notion", "method": "CONNECT", "path": "x"},
                   {"provider": "notion", "method": "GET", "path": "a%b"}):
        ok, detail = mod.action_collab_call(params, {})
        assert not ok


def test_missing_secret_refused_and_audited(mod):
    empty = FakeCtx()
    wire(mod, empty, FakeTransport())
    ok, detail = mod.action_collab_test({"provider": "notion"}, {})
    assert not ok and "notion_token" in detail
    assert empty.events == [("custom.collab.refused",
                             {"plugin": "collab-connect"})]


def test_broken_json_secret_refused(mod):
    ctx = FakeCtx(secrets={"trello_creds": "{not json"})
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_collab_test({"provider": "trello"}, {})
    assert not ok and "must be JSON" in detail and ctx.events


def test_lifecycle_and_caps(mod):
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.MAX_TEXT == 20000
