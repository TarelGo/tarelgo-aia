"""Offline tests for documents-connect (no kernel, no network).

Covers: manifest contract, the provider catalog, auth adapters (DocuSign
bearer from the JSON secret, PandaDoc bearer), the docusign.net host pin,
{account_id} substitution, path & method allowlists, envelope/doc-id
validation, refusal audit events, create/status mappings, secret masking
and the run_ctx vars contract — canned HTTP transport.
"""
import importlib.util
import json
import pathlib
import sys

from urllib.parse import urlparse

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
    m = load_module("documents_connect_fixture")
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
DOCUSIGN_CREDS = json.dumps({"access_token": "ds_tok", "account_id": "acct-12345678",
                             "api_host": "https://demo.docusign.net"})


def run_action(mod, name, params):
    run_ctx: dict = {}
    fn = getattr(mod, f"action_{name}")
    ok, detail = fn(dict(params), run_ctx)
    return ok, detail, run_ctx


def vars_of(run_ctx):
    return run_ctx.get("vars", {}).get("documents", {})


def test_manifest_contract():
    assert MANIFEST["name"] == "documents-connect"
    assert MANIFEST["default_on"] is False
    assert MANIFEST["on_failure"] == "fail-open"
    names = [a["name"] for a in MANIFEST["actions"]]
    assert names == ["dcm_providers", "dcm_test", "dcm_call",
                     "dcm_create_document", "dcm_document_status"]
    assert "custom.documents.refused" in MANIFEST["events"]


def test_providers_catalog(mod):
    ok, _, run_ctx = run_action(mod, "dcm_providers", {})
    assert ok and set(vars_of(run_ctx)["providers"]) == {"docusign", "pandadoc"}


def test_docusign_test_call(mod):
    mod.CTX = FakeCtx(secrets={"docusign_creds": DOCUSIGN_CREDS})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"name": "acct"})))
    ok, _, _ = run_action(mod, "dcm_test", {"provider": "docusign"})
    assert ok
    assert calls[0]["url"] == "https://demo.docusign.net/restapi/v2.1/accounts/acct-12345678"
    assert calls[0]["headers"]["Authorization"] == "Bearer ds_tok"


def test_pandadoc_test_call(mod):
    mod.CTX = FakeCtx(secrets={"pandadoc_token": "pd_tok"})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"results": []})))
    ok, _, _ = run_action(mod, "dcm_test", {"provider": "pandadoc"})
    assert ok and calls[0]["url"] == "https://api.pandadoc.com/public/v1/documents"
    assert calls[0]["headers"]["Authorization"] == "Bearer pd_tok"


def test_docusign_host_pinned(mod):
    mod.CTX = FakeCtx(secrets={"docusign_creds": json.dumps(
        {"access_token": "t", "account_id": "acct-12345678",
         "api_host": "https://evil.example.com"})})
    ok, detail, _ = run_action(mod, "dcm_test", {"provider": "docusign"})
    assert not ok and "must be a host under" in detail
    assert mod.CTX.events[-1][0] == "custom.documents.refused"


def test_docusign_host_requires_https(mod):
    mod.CTX = FakeCtx(secrets={"docusign_creds": json.dumps(
        {"access_token": "t", "account_id": "acct-12345678",
         "api_host": "http://demo.docusign.net"})})
    ok, detail, _ = run_action(mod, "dcm_test", {"provider": "docusign"})
    assert not ok and "https://" in detail


def test_missing_secret_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "dcm_test", {"provider": "docusign"})
    assert not ok and "docusign_creds" in detail


def test_unknown_provider_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "dcm_call", {"provider": "hellosign"})
    assert not ok and "unknown provider" in detail
    assert mod.CTX.events[-1][0] == "custom.documents.refused"


def test_create_envelope(mod):
    mod.CTX = FakeCtx(secrets={"docusign_creds": DOCUSIGN_CREDS})
    calls = install_transport(mod, lambda n, c: (201, json.dumps(
        {"envelopeId": "env-abc12345"})))
    ok, detail, run_ctx = run_action(mod, "dcm_create_document", {
        "provider": "docusign", "data": {"documents": [], "recipients": {}}})
    assert ok and vars_of(run_ctx)["document_id"] == "env-abc12345"
    body = json.loads(calls[0]["body"])
    assert body["status"] == "sent"
    assert urlparse(calls[0]["url"]).path == "/restapi/v2.1/accounts/acct-12345678/envelopes"


def test_create_pandadoc_document(mod):
    mod.CTX = FakeCtx(secrets={"pandadoc_token": "pd_tok"})
    calls = install_transport(mod, lambda n, c: (201, json.dumps(
        {"id": "doc9696", "status": "document.draft"})))
    ok, detail, run_ctx = run_action(mod, "dcm_create_document", {
        "provider": "pandadoc", "data": {"name": "Proposal",
                                         "recipients": [{"email": "c@d.com",
                                                         "role": "signer"}]}})
    assert ok and vars_of(run_ctx)["document_id"] == "doc9696"
    assert urlparse(calls[0]["url"]).path == "/public/v1/documents"


def test_create_requires_data(mod):
    mod.CTX = FakeCtx(secrets={"pandadoc_token": "pd_tok"})
    ok, detail, _ = run_action(mod, "dcm_create_document", {"provider": "pandadoc"})
    assert not ok and "must be a non-empty JSON object" in detail


def test_status_mappings(mod):
    mod.CTX = FakeCtx(secrets={"docusign_creds": DOCUSIGN_CREDS,
                               "pandadoc_token": "pd_tok"})
    install_transport(mod, lambda n, c: (200, json.dumps({"status": "completed"})))
    ok, detail, run_ctx = run_action(mod, "dcm_document_status", {
        "provider": "docusign", "document_id": "env-abc12345"})
    assert ok and vars_of(run_ctx)["status"] == "completed"
    ok, detail, run_ctx = run_action(mod, "dcm_document_status", {
        "provider": "pandadoc", "document_id": "doc9696"})
    assert ok and calls_status(run_ctx) == "completed"


def calls_status(run_ctx):
    return run_ctx.get("vars", {}).get("documents", {}).get("status", "")


def test_envelope_id_validation(mod):
    mod.CTX = FakeCtx(secrets={"docusign_creds": DOCUSIGN_CREDS})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, _ = run_action(mod, "dcm_document_status", {
        "provider": "docusign", "document_id": "bad../id!"})
    assert not ok


def test_path_and_method_allowlist(mod):
    mod.CTX = FakeCtx(secrets={"pandadoc_token": "pd_tok"})
    ok, detail, _ = run_action(mod, "dcm_call", {
        "provider": "pandadoc", "method": "GET", "path": "../etc"})
    assert not ok and "forbidden" in detail
    ok, detail, _ = run_action(mod, "dcm_call", {
        "provider": "pandadoc", "method": "CONNECT", "path": "public/v1/documents"})
    assert not ok and "not allowed" in detail


def test_secret_masking(mod):
    mod.CTX = FakeCtx(secrets={"pandadoc_token": "LONGSECRETVALUE"})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, run_ctx = run_action(mod, "dcm_call", {
        "provider": "pandadoc", "method": "GET", "path": "public/v1/documents"})
    combined = detail + json.dumps(vars_of(run_ctx))
    assert "LONGSECRETVALUE" not in combined


def test_body_cap(mod):
    mod.CTX = FakeCtx(secrets={"pandadoc_token": "pd_tok"})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, _ = run_action(mod, "dcm_call", {
        "provider": "pandadoc", "method": "POST", "path": "public/v1/documents",
        "data": {"blob": "y" * 70000}})
    assert not ok and "cap is" in detail
