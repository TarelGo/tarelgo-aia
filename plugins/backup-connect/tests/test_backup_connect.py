"""Offline tests for backup-connect (no kernel, no network).

Includes the published AWS Signature v4 test vector from the AWS
General Reference — the signing implementation is pinned to it.
"""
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
    def __init__(self, status=200, text=""):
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
    return load_module(f"tarelgo_backup_connect_test_{id(object())}")


@pytest.fixture()
def ctx():
    return FakeCtx()


def run(mod, action, params, ctx, transport=None):
    mod.CTX = ctx
    if transport is not None:
        mod._http_request = transport
    return action(params, {})


def test_sigv4_aws_reference_vector(mod):
    """AWS General Reference 'Example: GET object' vector (service=iam).

    The documented example signs content-type + host + x-amz-date and
    produces the well-known signature — our implementation must
    reproduce it byte-for-byte.
    """
    auth = mod._sigv4_authorization(
        method="GET", host="iam.amazonaws.com", uri="/",
        query="Action=ListUsers&Version=2010-05-08",
        payload_hash=mod._sha256_hex(b""),
        access_key="AKIDEXAMPLE",
        secret_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
        region="us-east-1", service="iam",
        amz_date="20150830T123600Z",
        signed_header_values={
            "content-type": "application/x-www-form-urlencoded; "
                            "charset=utf-8"})
    assert auth == ("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/"
                    "20150830/us-east-1/iam/aws4_request, "
                    "SignedHeaders=content-type;host;x-amz-date, "
                    "Signature=5d672d79c15b13162d9279b0855cfba6789a8edb"
                    "4c82c400e06b5924a6f2b5d7")


def test_sigv4_key_chain_deterministic(mod):
    k1 = mod._sigv4_signing_key("s", "20261227", "us-east-1", "s3")
    k2 = mod._sigv4_signing_key("s", "20261227", "us-east-1", "s3")
    k3 = mod._sigv4_signing_key("s", "20261228", "us-east-1", "s3")
    assert k1 == k2 and k1 != k3


def test_manifest_contract():
    m = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert m["name"] == "backup-connect"
    assert m["default_on"] is False and m["on_failure"] == "fail-open"
    assert {a["name"] for a in m["actions"]} == {
        "bk_targets", "bk_test", "bk_put", "bk_list", "bk_get"}
    assert set(m["permissions"]["secrets"]) == {
        "aws_access_key", "aws_secret_key", "backblaze_key_id",
        "backblaze_app_key", "wasabi_access_key", "wasabi_secret_key",
        "custom_access_key", "custom_secret_key"}
    assert set(m["permissions"]["network"]) == {
        "s3.amazonaws.com", "s3.us-west-004.backblazeb2.com",
        "s3.wasabisys.com"}
    assert "custom.backup.refused" in (m.get("events") or [])


def test_catalog_lists_secret_pairs(mod):
    run_ctx = {"vars": {}}
    mod.CTX = FakeCtx()
    ok, detail = mod.action_bk_targets({}, run_ctx)
    assert ok and "4 targets" in detail
    catalog = run_ctx["vars"]["backup"]["targets"]
    assert catalog["aws"]["secrets"] == ["aws_access_key", "aws_secret_key"]
    assert "applicationKey" in catalog["backblaze"]["secret_format"]
    assert "MinIO" in catalog["custom"]["label"]


def _aws_ctx():
    return FakeCtx(secrets={"aws_access_key": "AKIAIOSFODNN7EXAMPLE",
                            "aws_secret_key": "wJalrXUtnFEMI/K7MDENG/"
                                              "bPxRfiCYEXAMPLEKEY"})


def test_bk_test_signed_head(mod):
    ctx = _aws_ctx()
    transport = FakeTransport(200, "")
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_bk_test({"target": "aws",
                                     "bucket": "tarelgo-backups"}, {})
    assert ok and "HEAD tarelgo-backups" in detail
    call = transport.calls[0]
    assert call["method"] == "HEAD"
    assert call["url"] == "https://s3.amazonaws.com/tarelgo-backups"
    auth = call["headers"]["Authorization"]
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIAIOSFODNN7EXAMPLE/")
    assert "SignedHeaders=host;x-amz-content-sha256;x-amz-date" in auth
    assert call["headers"]["x-amz-date"].endswith("Z")


def test_bk_put_auto_key_and_cap(mod):
    ctx = _aws_ctx()
    transport = FakeTransport(200, "")
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_bk_put(
        {"target": "aws", "bucket": "tarelgo-backups",
         "data": {"agent": "aia", "when": "2026-12-27"}}, run_ctx)
    assert ok and "uploaded tarelgo-backups/" in detail
    call = transport.calls[0]
    assert call["method"] == "PUT"
    assert call["url"].startswith(
        "https://s3.amazonaws.com/tarelgo-backups/backups/")
    assert call["headers"]["Content-Type"] == "application/json"
    body = json.loads(call["body"])
    assert body == {"agent": "aia", "when": "2026-12-27"}
    stored = run_ctx["vars"]["backup"]
    assert stored["bytes"] > 0 and stored["key"].startswith("backups/")
    # oversized payload refused without a call
    ctx2 = _aws_ctx()
    ctx2._config = {"max_payload_kb": "1"}
    transport2 = FakeTransport()
    mod.CTX = ctx2
    mod._http_request = transport2
    ok, detail = mod.action_bk_put(
        {"target": "aws", "bucket": "b", "data": "x" * 2049}, {})
    assert not ok and "exceeds" in detail and transport2.calls == []
    # non-text payload refused
    ok, detail = mod.action_bk_put(
        {"target": "aws", "bucket": "b", "data": 12345}, {})
    assert not ok and "must be a JSON object or a string" in detail


def test_bk_key_validation(mod):
    ctx = _aws_ctx()
    transport = FakeTransport()
    ok, detail = run(mod, mod.action_bk_get,
                     {"target": "aws", "bucket": "abc",
                      "key": "../secret"}, ctx, transport)
    assert not ok and "'..'" in detail and transport.calls == []
    ok, detail = run(mod, mod.action_bk_get,
                     {"target": "aws", "bucket": "abc",
                      "key": "a/b/c.txt"}, ctx, FakeTransport(404, ""))
    assert not ok and "HTTP 404" in detail


def test_bk_list_xml_and_entity_gate(mod):
    ctx = _aws_ctx()
    listing = ('<?xml version="1.0" encoding="UTF-8"?>'
               '<ListBucketResult><IsTruncated>false</IsTruncated>'
               '<Contents><Key>backups/2026-12-27/s1.json</Key>'
               '<Size>128</Size><LastModified>2026-12-27T10:00:00Z'
               '</LastModified></Contents>'
               '<Contents><Key>backups/2026-12-26/s0.json</Key>'
               '<Size>64</Size><LastModified>2026-12-26T10:00:00Z'
               '</LastModified></Contents></ListBucketResult>')
    transport = FakeTransport(200, listing)
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_bk_list({"target": "aws",
                                     "bucket": "tarelgo-backups"}, run_ctx)
    assert ok and "2 object(s)" in detail and "s1.json" in detail
    call = transport.calls[0]
    assert call["params"] == {"list-type": "2", "prefix": "backups/",
                              "max-keys": "20"}
    assert call["url"] == "https://s3.amazonaws.com/tarelgo-backups"
    objects = run_ctx["vars"]["backup"]["objects"]
    assert objects[0]["key"] == "backups/2026-12-27/s1.json"
    assert objects[0]["size"] == "128"
    # ENTITY declaration refused BEFORE parsing
    transport2 = FakeTransport(200, '<!DOCTYPE x [<!ENTITY a "b">]'
                                    '<ListBucketResult/>')
    mod.CTX = _aws_ctx()
    mod._http_request = transport2
    ok, detail = mod.action_bk_list({"target": "aws",
                                     "bucket": "abc"}, {})
    assert not ok and "ENTITY" in detail
    # garbage XML refused
    mod._http_request = FakeTransport(200, "<not-xml at all>")
    ok, detail = mod.action_bk_list({"target": "aws",
                                     "bucket": "abc"}, {})
    assert not ok and "parseable" in detail


def test_bk_get_text_and_json(mod):
    ctx = _aws_ctx()
    transport = FakeTransport(200, '{"snapshot": true}')
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_bk_get(
        {"target": "aws", "bucket": "tarelgo-backups",
         "key": "backups/2026-12-27/s1.json"}, run_ctx)
    assert ok and "18 chars" in detail
    assert run_ctx["vars"]["backup"]["json"] == {"snapshot": True}
    assert transport.calls[0]["url"].endswith(
        "/tarelgo-backups/backups/2026-12-27/s1.json")


def test_endpoint_validation(mod):
    ctx = _aws_ctx()
    ctx._config = {"endpoint_custom": "http://minio.example.com"}
    ok, detail = run(mod, mod.action_bk_test,
                     {"target": "custom", "bucket": "abc"}, ctx,
                     FakeTransport())
    assert not ok and "https://" in detail
    ctx2 = _aws_ctx()
    ctx2._config = {"endpoint_custom": "https://user:pw@minio.example.com"}
    ok, detail = run(mod, mod.action_bk_test,
                     {"target": "custom", "bucket": "abc"}, ctx2,
                     FakeTransport())
    assert not ok and "credentials" in detail
    ctx3 = _aws_ctx()
    ctx3._config = {"endpoint_custom": "https://minio.example.com/nested"}
    ok, detail = run(mod, mod.action_bk_test,
                     {"target": "custom", "bucket": "abc"}, ctx3,
                     FakeTransport())
    assert not ok and "bare service root" in detail


def test_missing_secret_refused_and_audited(mod, ctx):
    ok, detail = run(mod, mod.action_bk_test,
                     {"target": "aws", "bucket": "abc"}, ctx)
    assert not ok and "aws_access_key" in detail
    assert ctx.events == [("custom.backup.refused",
                           {"plugin": "backup-connect"})]


def test_unknown_target_and_bucket_refused(mod, ctx):
    ok, detail = run(mod, mod.action_bk_test,
                     {"target": "ftp", "bucket": "abc"}, ctx)
    assert not ok and "unknown target" in detail and ctx.events
    ctx.events.clear()
    ok, detail = run(mod, mod.action_bk_test,
                     {"target": "aws", "bucket": "My_Bucket"}, ctx)
    assert not ok and "bucket" in detail and ctx.events


def test_no_delete_action_by_design(mod):
    for name in ("bk_delete", "bk_rm", "bk_remove"):
        assert not hasattr(mod, name)
    manifest = yaml.safe_load(
        (PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))
    assert all("delete" not in a["name"] for a in manifest["actions"])


def test_lifecycle_and_caps(mod):
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.TIMEOUT_S == 25.0
    assert mod.MAX_KEYS == 100
    assert mod.DEFAULT_PAYLOAD_KB == 100
    assert mod.MAX_PAYLOAD_KB_CAP == 1024
