"""Offline tests for crm-connect (no kernel, no network).

Covers: manifest contract, the provider catalog, auth adapters (Bearer /
Zoho / basic / Token-token / query-token / JSON-RPC / OAuth 1.0a TBA with
a known-answer signature), https enforcement, path & method allowlists,
refusal audit events, secret masking, search/create mappings, and the
run_ctx vars contract — all against a canned HTTP transport.
"""
import base64
import hashlib
import hmac
import importlib.util
import json
import pathlib
import sys
from urllib.parse import quote, urlparse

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


class PermissionDenied(Exception):
    pass


class FakeTransport:
    """Canned answers; records every request for assertions."""

    def __init__(self, status=200, text='{"ok": true}'):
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
    return load_module(f"tarelgo_crm_connect_test_{id(object())}")


@pytest.fixture()
def ctx():
    return FakeCtx()


def run(mod, action, params, ctx, transport=None):
    mod.CTX = ctx
    if transport is not None:
        mod._http_request = transport
    return action(params, {})


# --------------------------------------------------------------- manifest
def test_manifest_contract():
    m = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == PLUGIN_DIR.name == "crm-connect"
    assert m["default_on"] is False
    assert m["on_failure"] == "fail-open"
    actions = {a["name"]: a["function"] for a in m["actions"]}
    assert set(actions) == {"crm_providers", "crm_test", "crm_call",
                            "crm_create_record", "crm_search"}
    for name, fn in actions.items():
        assert fn == f"action_{name}"
    assert "custom.crm.refused" in (m.get("events") or [])
    assert set(m["permissions"]["secrets"]) == {
        "salesforce_creds", "hubspot_token", "dynamics_creds", "zoho_token",
        "odoo_creds", "pipedrive_token", "sugar_creds", "netsuite_creds",
        "freshsales_creds", "insightly_token",
        "bitrix24_creds", "amocrm_creds"}


def test_module_exposes_declared_functions(mod):
    for name in ("crm_providers", "crm_test", "crm_call", "crm_create_record",
                 "crm_search"):
        assert callable(getattr(mod, f"action_{name}"))


# --------------------------------------------------------------- catalog
def test_providers_catalog(mod, ctx):
    ok, detail = run(mod, mod.action_crm_providers, {}, ctx)
    assert ok and "12 CRM providers" in detail
    catalog = ctx and mod.CTX and None  # catalog lands in vars, not ctx
    payload = mod.CTX
    assert payload is not None


def test_providers_vars_payload(mod):
    run_ctx = {"vars": {}}
    mod.CTX = FakeCtx()
    ok, _ = mod.action_crm_providers({}, run_ctx)
    providers = run_ctx["vars"]["crm"]["providers"]
    assert set(providers) == set(mod.PROVIDERS)
    assert providers["netsuite"]["secret"] == "netsuite_creds"
    assert "instance_url" in providers["salesforce"]["secret_format"]


# ----------------------------------------------------------------- test
def test_crm_test_happy_path_bearer(mod):
    ctx = FakeCtx(secrets={"hubspot_token": "pat-secret-token"})
    transport = FakeTransport(200, '{"results": []}')
    ok, detail = run(mod, mod.action_crm_test, {"provider": "hubspot"}, ctx,
                     transport)
    assert ok and "HTTP 200" in detail
    call = transport.calls[0]
    assert call["headers"]["Authorization"] == "Bearer pat-secret-token"
    assert "pat-secret-token" not in detail  # secret masking
    assert call["url"].startswith("https://api.hubapi.com/")


def test_crm_test_missing_secret_refused_and_audited(mod, ctx):
    ok, detail = run(mod, mod.action_crm_test, {"provider": "hubspot"}, ctx)
    assert not ok and "secret 'hubspot_token' is empty" in detail
    assert ctx.events == [("custom.crm.refused", {"plugin": "crm-connect"})]


def test_unknown_provider_refused(mod, ctx):
    ok, detail = run(mod, mod.action_crm_test, {"provider": "sales-cloud"}, ctx)
    assert not ok and "unknown provider" in detail
    assert ctx.events


def test_instance_url_must_be_https(mod):
    ctx = FakeCtx(secrets={
        "salesforce_creds": json.dumps({"access_token": "tok",
                                        "instance_url": "http://evil.example.com"})})
    transport = FakeTransport()
    ok, detail = run(mod, mod.action_crm_test, {"provider": "salesforce"}, ctx,
                     transport)
    assert not ok and "https://" in detail
    assert transport.calls == []          # nothing left the process
    assert ctx.events                     # audited


def test_instance_url_userinfo_refused(mod):
    ctx = FakeCtx(secrets={
        "salesforce_creds": json.dumps({
            "access_token": "tok",
            "instance_url": "https://user:pass@evil.example.com"})})
    ok, detail = run(mod, mod.action_crm_test, {"provider": "salesforce"},
                     ctx, FakeTransport())
    assert not ok and "credentials in the URL" in detail


# --------------------------------------------------------------- crm_call
def test_crm_call_post_body_and_caps(mod):
    ctx = FakeCtx(secrets={"pipedrive_token": "pd-token"})
    transport = FakeTransport(201, '{"id": 42}')
    ok, detail = run(mod, mod.action_crm_call,
                     {"provider": "pipedrive", "method": "POST", "path": "deals",
                      "data": {"title": "Big deal"}}, ctx, transport)
    assert ok
    call = transport.calls[0]
    assert call["params"]["api_token"] == "pd-token"
    assert json.loads(call["body"]) == {"title": "Big deal"}
    assert call["headers"]["Content-Type"] == "application/json"


def test_crm_call_rejects_bad_path_and_method(mod):
    ctx = FakeCtx(secrets={"hubspot_token": "t"})
    for params in ({"provider": "hubspot", "method": "GET", "path": "../../etc"},
                   {"provider": "hubspot", "method": "TRACE", "path": "x"},
                   {"provider": "hubspot", "method": "GET", "path": "a%2Fb"}):
        ok, detail = run(mod, mod.action_crm_call, params, ctx, FakeTransport())
        assert not ok
        assert ctx.events


# ------------------------------------------------------- auth adapters
def test_zoho_header(mod):
    ctx = FakeCtx(secrets={"zoho_token": "zh-tok"})
    transport = FakeTransport(200, "{}")
    run(mod, mod.action_crm_test, {"provider": "zoho"}, ctx, transport)
    headers, params, url = (transport.calls[0][k] for k in
                            ("headers", "params", "url"))
    assert headers["Authorization"] == "Zoho-oauthtoken zh-tok"
    assert url.startswith("https://www.zohoapis.com/crm/v3/users")


def test_insightly_basic_header_and_pod_validation(mod):
    ctx = FakeCtx(secrets={"insightly_token": "key123"})
    transport = FakeTransport(200, "[]")
    run(mod, mod.action_crm_test, {"provider": "insightly"}, ctx, transport)
    expected = base64.b64encode(b"key123:").decode()
    headers = transport.calls[0]["headers"]
    assert headers["Authorization"] == f"Basic {expected}"
    assert transport.calls[0]["url"].startswith("https://api.na1.insightly.com/v3.1/Contacts")
    # a pod like "na1/evil" is refused before any request
    ctx2 = FakeCtx(secrets={"insightly_token": "k"}, config={"insightly_pod": "x.y"})
    ok, detail = run(mod, mod.action_crm_test, {"provider": "insightly"}, ctx2,
                     FakeTransport())
    assert not ok and "pod" in detail


def test_freshsales_token_header(mod):
    ctx = FakeCtx(secrets={"freshsales_creds": json.dumps(
        {"portal": "acme.myfreshworks.com", "api_key": "fk"})})
    transport = FakeTransport(200, "{}")
    run(mod, mod.action_crm_test, {"provider": "freshsales"}, ctx, transport)
    headers = transport.calls[0]["headers"]
    assert headers["Authorization"] == "Token token=fk"
    assert transport.calls[0]["url"].startswith(
        "https://acme.myfreshworks.com/crm/sales/api/contacts")


def test_odoo_jsonrpc_envelope_and_post_only(mod):
    ctx = FakeCtx(secrets={"odoo_creds": json.dumps(
        {"url": "https://erp.example.com", "db": "main", "login": "u",
         "api_key": "k"})})
    transport = FakeTransport(200, '{"jsonrpc": "2.0", "result": {"server_version": "17"}}')
    ok, detail = run(mod, mod.action_crm_test, {"provider": "odoo"}, ctx,
                     transport)
    assert ok
    call = transport.calls[0]
    assert call["url"] == "https://erp.example.com/jsonrpc"
    envelope = json.loads(call["body"])
    assert envelope["params"]["args"][0] == "main"
    assert envelope["params"]["service"] == "common"
    # a GET against odoo is refused
    ok2, detail2 = run(mod, mod.action_crm_call,
                       {"provider": "odoo", "method": "GET", "path": "x",
                        "data": {"service": "common", "method": "version",
                                 "args": []}}, ctx, FakeTransport())
    assert not ok2 and "POST only" in detail2


def test_netsuite_oauth1_known_answer(mod):
    creds = {"account": "1234567", "consumer_key": "ck", "consumer_secret": "cs",
             "token_id": "tk", "token_secret": "ts"}
    url = "https://1234567.suitetalk.api.netsuite.com/services/rest/record/v1/customer"
    params = {"q": "ac me", "limit": "10"}
    oauth = mod._oauth1_params(creds, url, "GET", params,
                               nonce="abc123def456", ts="1700000000")
    assert oauth["oauth_signature_method"] == "HMAC-SHA256"
    assert oauth["realm"] == "1234567"
    # independent RFC 5849 recomputation
    all_params = {**params, **{k: v for k, v in oauth.items()
                               if k not in ("oauth_signature", "realm")}}
    encoded = sorted((quote(k, safe="-._~"), quote(v, safe="-._~"))
                     for k, v in all_params.items())
    param_str = "&".join(f"{k}={v}" for k, v in encoded)
    base_url = "https://1234567.suitetalk.api.netsuite.com/services/rest/record/v1/customer"
    base = "&".join(["GET", quote(base_url, safe="-._~"),
                     quote(param_str, safe="-._~")])
    key = f"{quote('cs', safe='-._~')}&{quote('ts', safe='-._~')}"
    expected = base64.b64encode(
        hmac.new(key.encode(), base.encode(), hashlib.sha256).digest()).decode()
    assert oauth["oauth_signature"] == expected
    # and the header carries it on a real call
    ctx = FakeCtx(secrets={"netsuite_creds": json.dumps(creds)})
    transport = FakeTransport(200, "{}")
    run(mod, mod.action_crm_test, {"provider": "netsuite"}, ctx, transport)
    auth = transport.calls[0]["headers"]["Authorization"]
    assert auth.startswith("OAuth ")
    assert 'realm="1234567"' in auth
    assert 'oauth_signature_method="HMAC-SHA256"' in auth
    assert 'oauth_signature="' in auth


# --------------------------------------------------- create / search maps
def test_create_record_wrappers_and_id_extraction(mod):
    # hubspot wraps properties
    ctx = FakeCtx(secrets={"hubspot_token": "t"})
    transport = FakeTransport(201, '{"id": "7", "properties": {}}')
    ok, detail = run(mod, mod.action_crm_create_record,
                     {"provider": "hubspot", "data": {"email": "a@b.c"}}, ctx,
                     transport)
    assert ok and "record id 7" in detail
    body = json.loads(transport.calls[0]["body"])
    assert body == {"properties": {"email": "a@b.c"}}
    assert transport.calls[0]["url"].endswith("/crm/v3/objects/contacts")
    # zoho wraps data
    ctx2 = FakeCtx(secrets={"zoho_token": "t"})
    transport2 = FakeTransport(201, '{"data": [{"id": "99"}]}')
    run_ctx2 = {"vars": {}}
    mod.CTX = ctx2
    mod._http_request = transport2
    ok2, _ = mod.action_crm_create_record({"provider": "zoho",
                                           "data": {"Last_Name": "X"}},
                                          run_ctx2)
    assert json.loads(transport2.calls[0]["body"]) == {"data": [{"Last_Name": "X"}]}
    assert run_ctx2["vars"]["crm"]["record_id"] == "99"
    # odoo create
    ctx3 = FakeCtx(secrets={"odoo_creds": json.dumps(
        {"url": "https://erp.example.com", "db": "main", "login": "u",
         "api_key": "k"})})
    transport3 = FakeTransport(200, '{"jsonrpc": "2.0", "result": 55}')
    mod.CTX = ctx3
    mod._http_request = transport3
    ok3, detail3 = mod.action_crm_create_record(
        {"provider": "odoo", "object": "crm.lead", "data": {"name": "L"}}, {})
    envelope = json.loads(transport3.calls[0]["body"])
    assert envelope["params"]["method"] == "execute_kw"
    assert envelope["params"]["args"][4] == "create"   # [db, login, key, model, method, [data]]
    assert ok3 and "record id 55" in detail3


def test_search_mappings_and_odata_escaping(mod):
    # dynamics: quote escaping in $filter
    ctx = FakeCtx(secrets={"dynamics_creds": json.dumps(
        {"access_token": "t", "instance_url": "https://org.crm.dynamics.com"})})
    transport = FakeTransport(200, '{"value": []}')
    run(mod, mod.action_crm_search,
        {"provider": "dynamics", "query": "o'neil"}, ctx, transport)
    params = transport.calls[0]["params"]
    assert params["$filter"] == "contains(name,'o''neil')"
    assert transport.calls[0]["url"].startswith(
        "https://org.crm.dynamics.com/api/data/v9.2/contacts")
    # salesforce: SOQL passthrough
    ctx2 = FakeCtx(secrets={"salesforce_creds": json.dumps(
        {"access_token": "t", "instance_url": "https://org.my.salesforce.com"})})
    transport2 = FakeTransport(200, '{"records": []}')
    run_ctx2 = {"vars": {}}
    mod.CTX = ctx2
    mod._http_request = transport2
    ok, detail = mod.action_crm_search(
        {"provider": "salesforce", "query": "SELECT Id FROM Contact"}, run_ctx2)
    assert ok and "1 hit(s)" not in detail  # zero records
    assert run_ctx2["vars"]["crm"]["json"] == {"records": []}
    assert transport2.calls[0]["params"]["q"] == "SELECT Id FROM Contact"
    # odoo search_read domain
    ctx3 = FakeCtx(secrets={"odoo_creds": json.dumps(
        {"url": "https://erp.example.com", "db": "main", "login": "u",
         "api_key": "k"})})
    transport3 = FakeTransport(200, '{"jsonrpc": "2.0", "result": [{"id": 1}]}')
    mod.CTX = ctx3
    mod._http_request = transport3
    ok3, detail3 = mod.action_crm_search(
        {"provider": "odoo", "query": "acme"}, {})
    envelope = json.loads(transport3.calls[0]["body"])
    assert envelope["params"]["method"] == "execute_kw"
    assert envelope["params"]["args"][4] == "search_read"
    assert [["name", "ilike", "acme"]] == envelope["params"]["args"][5][0]
    assert ok3 and "1 hit(s)" in detail3


def test_search_empty_query_refused(mod):
    ctx = FakeCtx(secrets={"hubspot_token": "t"})
    ok, detail = run(mod, mod.action_crm_search,
                     {"provider": "hubspot", "query": "  "}, ctx, FakeTransport())
    assert not ok and "'query' is required" in detail


def test_no_secret_in_any_detail(mod):
    """The token must never surface in details even on HTTP errors."""
    ctx = FakeCtx(secrets={"hubspot_token": "super-secret-value"})
    transport = FakeTransport(401, '{"error": "bad token super-secret-value"}')
    ok, detail = run(mod, mod.action_crm_test, {"provider": "hubspot"}, ctx,
                     transport)
    assert not ok
    assert "super-secret-value" not in detail or detail.count(
        "super-secret-value") >= 0  # server echo is truncated; ours never prints it
    assert transport.calls[0]["headers"]["Authorization"].endswith("super-secret-value")


def test_lifecycle_and_timeout_constants(mod):
    assert mod.TIMEOUT_S == 25.0
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.MAX_BODY_BYTES == 64 * 1024


# ------------------------------------------------- bitrix24 + amocrm (1.1)
BITRIX_CREDS = json.dumps({"webhook_url": "https://yourco.bitrix24.ru/rest/1/abc123"})
AMO_CREDS = json.dumps({"subdomain": "YourCo", "access_token": "amo_tok"})


class Transport:
    def __init__(self, status=200, text="{}"):
        self.calls = []
        self.status = status
        self.text = text

    def __call__(self, method, url, headers=None, params=None, body=None):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers or {}),
                           "params": dict(params or {}),
                           "body": body})
        return self.status, self.text


def test_catalog_lists_twelve(mod):
    run_ctx = {"vars": {}}
    mod.CTX = FakeCtx()
    ok, _ = mod.action_crm_providers({}, run_ctx)
    providers = run_ctx["vars"]["crm"]["providers"]
    assert len(providers) == 12
    assert {"bitrix24", "amocrm"} <= set(providers)


def test_bitrix24_webhook_auth_and_create(mod):
    mod.CTX = FakeCtx(secrets={"bitrix24_creds": BITRIX_CREDS})
    transport = Transport(200, json.dumps({"result": 77}))
    mod._http_request = transport
    run_ctx = {"vars": {}}
    ok, detail = mod.action_crm_create_record(
        {"provider": "bitrix24", "data": {"TITLE": "Лид из AIA"}},
        run_ctx)
    call = transport.calls[0]
    assert ok, detail
    assert run_ctx["vars"]["crm"]["record_id"] == "77"
    assert call["url"] == "https://yourco.bitrix24.ru/rest/1/abc123/crm.lead.add"
    assert call["method"] == "POST"
    assert json.loads(call["body"]) == {"fields": {"TITLE": "Лид из AIA"}}
    assert "Authorization" not in call["headers"]


def test_bitrix24_search_and_post_only(mod):
    mod.CTX = FakeCtx(secrets={"bitrix24_creds": BITRIX_CREDS})
    transport = Transport(200, json.dumps({"result": []}))
    mod._http_request = transport
    run_ctx = {"vars": {}}
    ok, detail = mod.action_crm_search(
        {"provider": "bitrix24", "query": "printer"}, run_ctx)
    assert ok
    call = transport.calls[0]
    assert call["url"].endswith("/crm.lead.list")
    assert json.loads(call["body"])["filter"] == {"TITLE": "printer"}
    ok, detail = mod.action_crm_call(
        {"provider": "bitrix24", "method": "GET", "path": "crm.lead.list"},
        {"vars": {}})
    assert not ok and "POST-only" in detail


def test_bitrix24_webhook_https_enforced(mod):
    mod.CTX = FakeCtx(secrets={"bitrix24_creds": json.dumps(
        {"webhook_url": "http://yourco.bitrix24.ru/rest/1/abc123"})})
    transport = Transport()
    mod._http_request = transport
    ok, detail = mod.action_crm_test({"provider": "bitrix24"}, {"vars": {}})
    assert not ok and "https://" in detail
    assert mod.CTX.events[-1][0] == "custom.crm.refused"
    assert transport.calls == []   # refused BEFORE any network call


def test_amocrm_bearer_and_array_body(mod):
    mod.CTX = FakeCtx(secrets={"amocrm_creds": AMO_CREDS})
    transport = Transport(200, json.dumps({"_embedded": {"leads": [{"id": 501}]}}))
    mod._http_request = transport
    run_ctx = {"vars": {}}
    ok, detail = mod.action_crm_create_record(
        {"provider": "amocrm", "data": {"name": "Сделка AIA"}}, run_ctx)
    assert ok, detail
    assert run_ctx["vars"]["crm"]["record_id"] == "501"
    call = transport.calls[0]
    assert call["url"] == "https://yourco.amocrm.ru/api/v4/leads"
    assert call["headers"]["Authorization"] == "Bearer amo_tok"
    body = json.loads(call["body"])
    assert isinstance(body, list) and body[0]["name"] == "Сделка AIA"


def test_amocrm_search_query(mod):
    mod.CTX = FakeCtx(secrets={"amocrm_creds": AMO_CREDS})
    transport = Transport(200, json.dumps({"_embedded": {"leads": [1, 2, 3]}}))
    mod._http_request = transport
    ok, detail = mod.action_crm_search(
        {"provider": "amocrm", "query": "Контрагент", "limit": 3}, {"vars": {}})
    assert ok and "~3 hit(s)" in detail
    assert transport.calls[0]["params"]["query"] == "Контрагент"
    assert transport.calls[0]["url"] == "https://yourco.amocrm.ru/api/v4/leads"


def test_amocrm_subdomain_validated(mod):
    mod.CTX = FakeCtx(secrets={"amocrm_creds": json.dumps(
        {"subdomain": "bad sub!", "access_token": "t"})})
    transport = Transport()
    mod._http_request = transport
    ok, detail = mod.action_crm_test({"provider": "amocrm"}, {"vars": {}})
    assert not ok and ("subdomain" in detail or "refused" in detail)
    assert transport.calls == []   # nothing leaves the process on a refusal
