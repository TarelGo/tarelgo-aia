"""Offline tests for erp-connect (no kernel, no network).

Covers: manifest contract, the provider catalog, the 1C basic auth +
private-http policy, the Tally private-host refusal, OData escaping and
$-option pass-through, the Tally Export envelope shape (xml-escaped),
Cyrillic path encoding, path & method allowlists, refusal audit events,
secret masking and the run_ctx vars contract — canned HTTP transport.
"""
import base64
import importlib.util
import json
import pathlib
import sys
from urllib.parse import unquote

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
    m = load_module("erp_connect_fixture")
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
ONEC_CREDS = json.dumps({"url": "https://erp.yourco.ru/erppub",
                         "username": "od", "password": "onec_pass"})
ONEC_LAN = json.dumps({"url": "http://192.168.1.10/erppub",
                       "username": "od", "password": "onec_pass"})
TALLY_CREDS = json.dumps({"host": "127.0.0.1", "port": 9000})


def run_action(mod, name, params):
    run_ctx: dict = {}
    fn = getattr(mod, f"action_{name}")
    ok, detail = fn(dict(params), run_ctx)
    return ok, detail, run_ctx


def vars_of(run_ctx):
    return run_ctx.get("vars", {}).get("erp", {})


def test_manifest_contract():
    assert MANIFEST["name"] == "erp-connect"
    assert MANIFEST["default_on"] is False
    assert MANIFEST["on_failure"] == "fail-open"
    names = [a["name"] for a in MANIFEST["actions"]]
    assert names == ["erp_providers", "erp_test", "erp_call",
                     "erp_odata_query", "erp_tally_export"]
    assert "custom.erp.refused" in MANIFEST["events"]


def test_providers_catalog(mod):
    ok, _, run_ctx = run_action(mod, "erp_providers", {})
    assert ok and set(vars_of(run_ctx)["providers"]) == {"1c", "tally"}


def test_onec_auth_and_url(mod):
    mod.CTX = FakeCtx(secrets={"onec_creds": ONEC_CREDS})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"value": []})))
    ok, _, _ = run_action(mod, "erp_test", {"provider": "1c"})
    assert ok
    basic = base64.b64encode(b"od:onec_pass").decode()
    assert calls[0]["url"] == "https://erp.yourco.ru/erppub/odata/standard.odata/$metadata"
    assert calls[0]["headers"]["Authorization"] == f"Basic {basic}"
    assert calls[0]["params"]["$format"] == "json"


def test_onec_private_http_allowed(mod):
    mod.CTX = FakeCtx(secrets={"onec_creds": ONEC_LAN})
    install_transport(mod, lambda n, c: (200, json.dumps({"value": []})))
    ok, _, _ = run_action(mod, "erp_test", {"provider": "1c"})
    assert ok


def test_onec_public_http_refused(mod):
    mod.CTX = FakeCtx(secrets={"onec_creds": json.dumps(
        {"url": "http://erp.yourco.ru/erppub", "username": "od",
         "password": "p"})})
    ok, detail, _ = run_action(mod, "erp_test", {"provider": "1c"})
    assert not ok and "loopback/private" in detail
    assert mod.CTX.events[-1][0] == "custom.erp.refused"


def test_tally_private_only(mod):
    mod.CTX = FakeCtx(secrets={"tally_creds": json.dumps(
        {"host": "tally.example.com", "port": 9000})})
    ok, detail, _ = run_action(mod, "erp_test", {"provider": "tally"})
    assert not ok and "no authentication" in detail
    assert mod.CTX.events[-1][0] == "custom.erp.refused"


def test_tally_loopback_ok(mod):
    mod.CTX = FakeCtx(secrets={"tally_creds": TALLY_CREDS})
    calls = install_transport(mod, lambda n, c: (200, "<ENVELOPE><BODY/></ENVELOPE>"))
    ok, _, _ = run_action(mod, "erp_test", {"provider": "tally"})
    assert ok and calls[0]["url"] == "http://127.0.0.1:9000"
    assert b"TALLYREQUEST>Export<" in calls[0]["body"]


def test_odata_query_mapping(mod):
    mod.CTX = FakeCtx(secrets={"onec_creds": ONEC_CREDS})
    calls = install_transport(mod, lambda n, c: (200, json.dumps(
        {"value": [{"Ref_Key": "1"}]})))
    ok, detail, run_ctx = run_action(mod, "erp_odata_query", {
        "provider": "1c", "resource": "Catalog_Контрагенты",
        "query": {"$top": 5, "$orderby": "Description",
                  "$filter": "Description eq 'Рога и Копыта'"}})
    assert ok and "~1 row(s)" in detail
    params = calls[0]["params"]
    assert params["$top"] == "5"
    assert params["$filter"] == "Description eq ''Рога и Копыта''"
    path = unquote(calls[0]["url"].split("/standard.odata/")[-1])
    assert path.startswith("Catalog_Контрагенты")


def test_odata_top_clamped(mod):
    mod.CTX = FakeCtx(secrets={"onec_creds": ONEC_CREDS})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"value": []})))
    run_action(mod, "erp_odata_query", {
        "provider": "1c", "resource": "Catalog_Номенклатура",
        "query": {"$top": 5000}})
    assert calls[0]["params"]["$top"] == "100"


def test_odata_requires_resource(mod):
    mod.CTX = FakeCtx(secrets={"onec_creds": ONEC_CREDS})
    ok, detail, _ = run_action(mod, "erp_odata_query", {"provider": "1c"})
    assert not ok and "required" in detail


def test_odata_mapping_refused_for_tally(mod):
    mod.CTX = FakeCtx(secrets={"tally_creds": TALLY_CREDS})
    ok, detail, _ = run_action(mod, "erp_odata_query", {"provider": "tally"})
    assert not ok and "1C OData" in detail


def test_tally_export_envelope(mod):
    mod.CTX = FakeCtx(secrets={"tally_creds": TALLY_CREDS})
    calls = install_transport(mod, lambda n, c: (200, "<TALLYXML/>"))
    ok, detail, _ = run_action(mod, "erp_tally_export", {
        "provider": "tally", "report": "DayBook",
        "from": "20260401", "to": "20260430", "company": "Acme <Ltd>"})
    assert ok and "chars of XML" in detail
    xml = calls[0]["body"].decode()
    assert "<REPORTNAME>DayBook</REPORTNAME>" in xml
    assert "<SVFROMDATE>20260401</SVFROMDATE>" in xml
    assert "Acme &lt;Ltd&gt;" in xml


def test_tally_export_validation(mod):
    mod.CTX = FakeCtx(secrets={"tally_creds": TALLY_CREDS})
    ok, detail, _ = run_action(mod, "erp_tally_export", {
        "provider": "tally", "report": "Bad<Report>",
        "from": "20260401", "to": "20260430"})
    assert not ok and "plain Tally report" in detail
    ok, detail, _ = run_action(mod, "erp_tally_export", {
        "provider": "tally", "report": "DayBook",
        "from": "01.04.2026", "to": "20260430"})
    assert not ok and "YYYYMMDD" in detail
    ok, detail, _ = run_action(mod, "erp_tally_export", {"provider": "1c"})
    assert not ok and "Tally mapping" in detail


def test_missing_secret_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "erp_test", {"provider": "1c"})
    assert not ok and "onec_creds" in detail


def test_unknown_erp_refused(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "erp_call", {"provider": "galaktika"})
    assert not ok and "unknown ERP" in detail
    assert mod.CTX.events[-1][0] == "custom.erp.refused"


def test_path_allowlist(mod):
    mod.CTX = FakeCtx(secrets={"onec_creds": ONEC_CREDS})
    ok, detail, _ = run_action(mod, "erp_call", {
        "provider": "1c", "method": "GET",
        "path": "Catalog_X?$filter=..'"})
    assert not ok and "forbidden" in detail
    ok, detail, _ = run_action(mod, "erp_call", {
        "provider": "1c", "method": "POST", "path": ""})
    assert not ok and "needs a resource path" in detail


def test_tally_get_refused(mod):
    mod.CTX = FakeCtx(secrets={"tally_creds": TALLY_CREDS})
    ok, detail, _ = run_action(mod, "erp_call", {
        "provider": "tally", "method": "GET", "path": ""})
    assert not ok and "XML-over-POST" in detail


def test_secret_masking(mod):
    mod.CTX = FakeCtx(secrets={"onec_creds": ONEC_CREDS})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, run_ctx = run_action(mod, "erp_call", {
        "provider": "1c", "method": "GET", "path": "Catalog_X"})
    combined = detail + json.dumps(vars_of(run_ctx))
    assert "onec_pass" not in combined
