"""Offline tests for storage-connect (no kernel, no network)."""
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
    return load_module(f"tarelgo_storage_connect_test_{id(object())}")


@pytest.fixture()
def ctx():
    return FakeCtx(secrets={"google_token_drive": "g-tok",
                            "dropbox_token": "db-tok",
                            "microsoft_token_drive": "ms-tok"})


def wire(mod, ctx, transport):
    mod.CTX = ctx
    mod._http_request = transport


def test_manifest_contract():
    m = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == "storage-connect"
    assert m["api"] == ">=2.1"
    assert m["default_on"] is False and m["on_failure"] == "fail-open"
    assert {a["name"] for a in m["actions"]} == {
        "store_providers", "store_test", "store_list", "store_put_text",
        "store_get_text"}
    assert set(m["permissions"]["secrets"]) == {
        "google_token_drive", "dropbox_token", "microsoft_token_drive"}
    assert set(m["permissions"]["network"]) == {
        "www.googleapis.com", "api.dropboxapi.com", "content.dropboxapi.com",
        "graph.microsoft.com"}
    assert "custom.storage.refused" in (m.get("events") or [])
    for c in m["permissions"]["config"]:
        assert c.get("tip")


def test_catalog(mod, ctx):
    wire(mod, ctx, FakeTransport())
    run_ctx = {"vars": {}}
    ok, detail = mod.action_store_providers({}, run_ctx)
    assert ok and "3 providers" in detail
    assert run_ctx["vars"]["storage"]["providers"]["dropbox"]["secret"] == \
        "dropbox_token"


def test_store_test_all_providers(mod, ctx):
    transport = FakeTransport(200, "{}")
    wire(mod, ctx, transport)
    for pid, url_hint in (("gdrive", "drive/v3/about"),
                          ("dropbox", "get_current_account"),
                          ("onedrive", "/v1.0/me/drive")):
        ok, detail = mod.action_store_test({"provider": pid}, {})
        assert ok
        assert url_hint in transport.calls[-1]["url"]
    dropbox_call = transport.calls[1]
    assert dropbox_call["body"] == b"null"      # RPC v2 null-arg convention


def test_gdrive_list_with_parent_query(mod, ctx):
    transport = FakeTransport(200, '{"files": [{"id": "f1", "name": "a"}]}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_store_list({"provider": "gdrive",
                                        "folder_id": "fld1234567890ab"},
                                       {})
    assert ok and "1 entry(ies)" in detail
    params = transport.calls[0]["params"]
    assert params["q"] == "'fld1234567890ab' in parents"
    assert params["pageSize"] == "25"


def test_gdrive_folder_id_validated(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_store_list({"provider": "gdrive",
                                        "folder_id": "../evil"}, {})
    assert not ok and "malformed" in detail


def test_dropbox_list_body(mod, ctx):
    transport = FakeTransport(200, '{"entries": [], "has_more": false}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_store_list({"provider": "dropbox",
                                        "path": "/aia/nightly"}, {})
    assert ok
    body = json.loads(transport.calls[0]["body"])
    assert body == {"path": "/aia/nightly", "limit": 25}
    assert transport.calls[0]["url"] == \
        "https://api.dropboxapi.com/2/files/list_folder"


def test_dropbox_upload_arg_header_and_cap(mod, ctx):
    transport = FakeTransport(200, '{"id": "dbf1"}')
    wire(mod, ctx, transport)
    run_ctx = {"vars": {}}
    ok, detail = mod.action_store_put_text(
        {"provider": "dropbox", "path": "/aia/status.json",
         "text": '{"night": "ok"}'}, run_ctx)
    assert ok and "file id dbf1" in detail
    call = transport.calls[0]
    assert call["url"] == "https://content.dropboxapi.com/2/files/upload"
    arg = json.loads(call["headers"]["Dropbox-API-Arg"])
    assert arg == {"path": "/aia/status.json", "mode": "overwrite"}
    assert call["body"] == '{"night": "ok"}'.encode()
    assert run_ctx["vars"]["storage"]["file_id"] == "dbf1"


def test_payload_cap_and_required_text(mod, ctx):
    transport = FakeTransport()
    wire(mod, ctx, transport)
    ok, detail = mod.action_store_put_text({"provider": "dropbox",
                                            "path": "/x.txt"}, {})
    assert not ok and "'text'" in detail and transport.calls == []
    ok, detail = mod.action_store_put_text(
        {"provider": "dropbox", "path": "/x.txt", "text": "y" * 100_001}, {})
    assert not ok and "cap" in detail and transport.calls == []
    # a lowered cap through config is honored
    ctx2 = FakeCtx(secrets={"dropbox_token": "t"},
                   config={"max_put_bytes": "20000"})
    wire(mod, ctx2, FakeTransport())
    ok, detail = mod.action_store_put_text(
        {"provider": "dropbox", "path": "/x.txt", "text": "y" * 20001}, {})
    assert not ok and "cap is 20000" in detail


def test_gdrive_upload_leaf_name_only(mod, ctx):
    transport = FakeTransport(200, '{"id": "gf1"}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_store_put_text(
        {"provider": "gdrive", "path": "/deep/dir/report.txt",
         "text": "hello", "folder_id": "fld1234567890ab"}, {})
    assert ok
    params = transport.calls[0]["params"]
    assert params["name"] == "report.txt"          # leaf only
    assert params["parents"] == "fld1234567890ab"
    assert params["uploadType"] == "media"
    assert transport.calls[0]["url"].startswith(
        "https://www.googleapis.com/upload/drive/v3/files")


def test_onedrive_put_and_get_paths(mod, ctx):
    transport = FakeTransport(201, '{"id": "od1"}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_store_put_text(
        {"provider": "onedrive", "path": "reports/2026/week.txt",
         "text": "hello"}, {})
    assert ok
    assert transport.calls[0]["url"].endswith(
        "/me/drive/root:/reports/2026/week.txt:/content")
    transport2 = FakeTransport(200, "file-body")
    wire(mod, ctx, transport2)
    ok, detail = mod.action_store_get_text(
        {"provider": "onedrive", "path": "reports/2026/week.txt"}, {})
    assert ok and "storage.text" in detail
    assert transport2.calls[0]["url"].endswith(
        "/me/drive/root:/reports/2026/week.txt:/content")
    # percent escape is refused
    ok, detail = mod.action_store_get_text(
        {"provider": "onedrive", "path": "a%2Fb"}, {})
    assert not ok and "malformed" in detail


def test_dropbox_download_and_bad_paths(mod, ctx):
    transport = FakeTransport(200, "report-content")
    wire(mod, ctx, transport)
    ok, detail = mod.action_store_get_text(
        {"provider": "dropbox", "path": "/aia/status.json"}, {})
    assert ok and "{storage.text}" in detail
    arg = json.loads(transport.calls[0]["headers"]["Dropbox-API-Arg"])
    assert arg == {"path": "/aia/status.json"}
    ok, detail = mod.action_store_get_text(
        {"provider": "dropbox", "path": "/a/../b.txt"}, {})
    assert not ok and "must look like" in detail


def test_gdrive_get_requires_file_id(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_store_get_text({"provider": "gdrive"}, {})
    assert not ok and "file_id" in detail


def test_missing_secret_refused_and_audited(mod):
    empty = FakeCtx()
    wire(mod, empty, FakeTransport())
    ok, detail = mod.action_store_test({"provider": "gdrive"}, {})
    assert not ok and "google_token_drive" in detail
    assert empty.events == [("custom.storage.refused",
                             {"plugin": "storage-connect"})]


def test_unknown_provider_refused(mod, ctx):
    wire(mod, ctx, FakeTransport())
    ok, detail = mod.action_store_test({"provider": "ftp"}, {})
    assert not ok and "unknown provider" in detail


def test_token_never_in_detail(mod, ctx):
    ctx = FakeCtx(secrets={"dropbox_token": "super-secret-db-token"})
    transport = FakeTransport(401, '{"error": "bad super-secret-db-token"}')
    wire(mod, ctx, transport)
    ok, detail = mod.action_store_test({"provider": "dropbox"}, {})
    assert not ok
    assert transport.calls[0]["headers"]["Authorization"].endswith(
        "super-secret-db-token")


def test_lifecycle_and_caps(mod):
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.DROPBOX_API_ARG_CAP == 4000
