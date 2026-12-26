"""Offline tests for payments-connect (no kernel, no network).

Covers: manifest contract, the provider catalog, auth adapters (Bearer /
basic / PayPal OAuth with a canned token / Alipay RSA2 known-answer
signature verified with an independent pow() check), https enforcement,
the alipay.com gateway pin, path & method allowlists, id validation,
refusal audit events, pre-mapped create/get mappings, secret masking and
the run_ctx vars contract — all against a canned HTTP transport.
"""
import base64
import hashlib
import importlib.util
import json
import pathlib
import sys
from urllib.parse import parse_qs, urlparse

import pytest
import yaml

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "plugin.py"

REPO = PLUGIN_DIR.parent.parent
sys.path.insert(0, str(REPO))

# A TEST-ONLY 1023-bit RSA key (never used for anything real).
TEST_PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "@PEM_BODY@\n"
    "-----END RSA PRIVATE KEY-----\n"
)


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


def load_with(secrets=None, config=None):
    mod = load_module(f"payments_connect_{id(FakeCtx)}")
    ctx = FakeCtx(secrets=secrets, config=config)
    mod.on_load(ctx)
    return mod, ctx


@pytest.fixture()
def mod():
    m = load_module("payments_connect_fixture")
    m._TOKENS.clear()
    m.CTX = None
    return m


# ------------------------------------------------------------- canned HTTP
class FakeResponse:
    def __init__(self, status, text):
        self.status_code = status
        self.text = text


def install_transport(mod, handler):
    calls = []

    def fake_request(method, url, headers=None, params=None, body=None,
                     form=False):
        calls.append({"method": method, "url": url, "headers": dict(headers or {}),
                      "params": params, "body": body, "form": form})
        return handler(len(calls), calls[-1])

    mod._http_request = fake_request
    return calls


MANIFEST = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))


def run_action(mod, name, params):
    run_ctx: dict = {}
    fn = getattr(mod, f"action_{name}")
    ok, detail = fn(dict(params), run_ctx)
    return ok, detail, run_ctx


def test_manifest_contract():
    assert MANIFEST["name"] == "payments-connect"
    assert str(MANIFEST["api"]).startswith(">=")
    assert MANIFEST["default_on"] is False
    assert MANIFEST["on_failure"] == "fail-open"
    names = [a["name"] for a in MANIFEST["actions"]]
    assert names == ["pay_providers", "pay_test", "pay_call",
                     "pay_create_payment", "pay_get_payment"]
    assert "custom.payments.refused" in MANIFEST["events"]
    assert all(f"action_{n}" == a["function"]
               for n, a in zip(names, MANIFEST["actions"]))


def test_providers_catalog(mod):
    ok, detail, run_ctx = run_action(mod, "pay_providers", {})
    assert ok and len(run_ctx["vars"]["payments"]["providers"]) == 6
    assert set(run_ctx["vars"]["payments"]["providers"]) == {
        "stripe", "paypal", "yookassa", "razorpay", "cloudpayments", "alipay"}
    assert "sk_live_" in run_ctx["vars"]["payments"]["providers"]["stripe"]["secret_format"]


def test_stripe_bearer_and_form_body(mod):
    mod.CTX = FakeCtx(secrets={"stripe_token": "sk_test_x"})
    calls = install_transport(
        mod, lambda n, c: (200, json.dumps({"id": "pi_123", "object": "payment_intent"})))
    ok, detail, run_ctx = run_action(mod, "pay_create_payment", {
        "provider": "stripe",
        "data": {"amount": 1490, "currency": "usd",
                 "metadata": {"order_id": "A-7"}}})
    assert ok and run_ctx["vars"]["payments"]["payment_id"] == "pi_123"
    call = calls[0]
    assert call["url"] == "https://api.stripe.com/v1/payment_intents"
    assert call["headers"]["Authorization"] == "Bearer sk_test_x"
    assert b"amount=1490" in call["body"] and b"currency=usd" in call["body"]
    assert b"metadata%5Border_id%5D=A-7" in call["body"] or \
        b"metadata[order_id]=A-7" in call["body"]


def test_yookassa_basic_idempotence(mod):
    mod.CTX = FakeCtx(secrets={"yookassa_creds": json.dumps({"shop_id": "123", "secret_key": "live_key"})})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"id": "pay-1"})))
    ok, detail, run_ctx = run_action(mod, "pay_create_payment", {
        "provider": "yookassa",
        "data": {"value": "1490.00", "currency": "rub", "description": "AIA"}})
    assert ok and run_ctx["vars"]["payments"]["payment_id"] == "pay-1"
    call = calls[0]
    assert call["url"] == "https://api.yookassa.ru/v3/payments"
    basic = base64.b64encode(b"123:live_key").decode()
    assert call["headers"]["Authorization"] == f"Basic {basic}"
    assert "Idempotence-Key" in call["headers"]
    body = json.loads(call["body"])
    assert body["amount"] == {"value": "1490.00", "currency": "RUB"}


def test_razorpay_currency_default(mod):
    mod.CTX = FakeCtx(secrets={"razorpay_creds": json.dumps({"key_id": "rzp_live_k", "key_secret": "s"})})
    calls = install_transport(mod, lambda n, c: (200, json.dumps({"id": "order_9"})))
    ok, _, run_ctx = run_action(mod, "pay_create_payment", {
        "provider": "razorpay", "data": {"amount": 49900}})
    assert ok and run_ctx["vars"]["payments"]["payment_id"] == "order_9"
    body = json.loads(calls[0]["body"])
    assert body["currency"] == "INR"


def test_paypal_oauth_flow(mod):
    seq = [
        (200, json.dumps({"access_token": "PP-AT-1", "expires_in": 3600})),
        (201, json.dumps({"id": "5OJ123", "status": "CREATED"})),
        (201, json.dumps({"id": "5OJ123", "status": "CREATED"})),
    ]

    def handler(n, call):
        return seq[n - 1] if n <= len(seq) else seq[-1]

    calls = install_transport(mod, handler)
    creds = {"client_id": "cid", "client_secret": "csecret", "env": "sandbox"}
    mod.CTX = FakeCtx(secrets={"paypal_creds": json.dumps(creds)})
    ok, _, _ = run_action(mod, "pay_test", {"provider": "paypal"})
    assert ok and "grant_type=client_credentials" in calls[0]["body"].decode()
    assert calls[0]["url"] == "https://api-m.sandbox.paypal.com/v1/oauth2/token"
    # cached: second create does NOT re-fetch the token
    ok, _, run_ctx = run_action(mod, "pay_create_payment", {
        "provider": "paypal", "data": {"purchase_units": [{"amount": {"currency_code": "USD", "value": "5.00"}}]}})
    assert ok and run_ctx["vars"]["payments"]["payment_id"] == "5OJ123"
    assert len(calls) == 3 and "oauth2/token" not in calls[2]["url"]
    assert calls[2]["headers"]["Authorization"] == "Bearer PP-AT-1"
    # token never leaks into details
    assert "PP-AT-1" not in run_ctx.get("vars", {}).get("payments", {}).get("text", "")


def test_alipay_rsa2_known_answer(mod):
    pem = TEST_PEM.replace("@PEM_BODY@", _pem_body())
    n, d = mod._parse_private_pem(pem)
    message = b"app_id=2021&method=alipay.trade.query"
    sig = mod._rsa_sha256_sign(message, n, d)
    # independent verify: pow(sig, e, n) must reassemble to 00 01 FF.. 00 DigestInfo||H
    k = (n.bit_length() + 7) // 8
    em = pow(int.from_bytes(sig, "big"), 65537, n).to_bytes(k, "big")
    assert em[0:2] == b"\x00\x01"
    digestinfo = bytes.fromhex("3031300d060960864801650304020105000420")
    expected_tail = digestinfo + hashlib.sha256(message).digest()
    assert em.endswith(expected_tail)
    assert em.count(b"\xff") >= 8


def test_alipay_signed_request_shape(mod):
    pem = TEST_PEM.replace("@PEM_BODY@", _pem_body())
    calls = install_transport(mod, lambda n, c: (200, json.dumps(
        {"alipay_trade_query_response": {"code": "10000", "msg": "Success"}})))
    mod.CTX = FakeCtx(secrets={"alipay_creds": json.dumps(
        {"app_id": "2021000123", "private_key": pem})})
    ok, _, run_ctx = run_action(mod, "pay_get_payment", {
        "provider": "alipay", "payment_id": "2026122714001234567890123"})
    assert ok
    call = calls[0]
    assert call["url"] == "https://openapi.alipay.com/gateway.do"
    assert call["form"] is True
    form = {k: v[0] for k, v in parse_qs(call["body"].decode()).items()}
    assert form["sign_type"] == "RSA2" and form["app_id"] == "2021000123"
    assert form["biz_content"] and "trade_no" in form["biz_content"]
    assert form.get("sign")
    # signature covers the sorted sign content without `sign`
    params = {k: v for k, v in form.items() if k != "sign"}
    content = "&".join(f"{a}={b}" for a, b in sorted(params.items()) if b != "")
    n, d = mod._parse_private_pem(pem)
    sig = base64.b64decode(form["sign"])
    kk = (n.bit_length() + 7) // 8
    em = pow(int.from_bytes(sig, "big"), 65537, n).to_bytes(kk, "big")
    assert em.endswith(bytes.fromhex(
        "3031300d060960864801650304020105000420") +
        hashlib.sha256(content.encode()).digest())


def test_alipay_gateway_pinned(mod):
    pem = TEST_PEM.replace("@PEM_BODY@", _pem_body())
    mod.CTX = FakeCtx(secrets={"alipay_creds": json.dumps(
        {"app_id": "x", "private_key": pem,
         "gateway": "https://evil.example.com/gateway"})})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, _ = run_action(mod, "pay_test", {"provider": "alipay"})
    assert not ok and "gateway must be a host under" in detail


def test_https_enforced_on_targets(mod):
    install_transport(mod, lambda n, c: (200, "{}"))
    mod.CTX = FakeCtx(secrets={
        "stripe_token": "sk_test_x",
        "alipay_creds": json.dumps(
            {"app_id": "x", "private_key":
             TEST_PEM.replace("@PEM_BODY@", _pem_body()),
             "gateway": "http://openapi.alipay.com/gateway.do"})})
    ok, detail, _ = run_action(mod, "pay_test", {"provider": "alipay"})
    assert not ok and "https://" in detail


def test_unknown_provider_refused_and_audited(mod):
    mod.CTX = FakeCtx()
    ok, detail, _ = run_action(mod, "pay_call", {"provider": "gopay"})
    assert not ok and "unknown provider" in detail
    assert mod.CTX.events and mod.CTX.events[0][0] == "custom.payments.refused"


def test_missing_secret_refused(mod):
    mod.CTX = FakeCtx()   # no secrets at all
    ok, detail, _ = run_action(mod, "pay_test", {"provider": "stripe"})
    assert not ok and "stripe_token" in detail
    assert mod.CTX.events and mod.CTX.events[-1][0] == "custom.payments.refused"


def test_bad_json_secret_refused(mod):
    mod.CTX = FakeCtx(secrets={"yookassa_creds": "{not json"})
    ok, detail, _ = run_action(mod, "pay_test", {"provider": "yookassa"})
    assert not ok and "must be JSON" in detail


def test_path_allowlist_and_methods(mod):
    mod.CTX = FakeCtx(secrets={"stripe_token": "sk_test_x"})
    ok, detail, _ = run_action(mod, "pay_call", {
        "provider": "stripe", "method": "GET", "path": "../admin"})
    assert not ok and "forbidden" in detail
    ok, detail, _ = run_action(mod, "pay_call", {
        "provider": "stripe", "method": "TRACE", "path": "v1/balance"})
    assert not ok and "not allowed" in detail


def test_payment_id_validation(mod):
    mod.CTX = FakeCtx(secrets={"stripe_token": "sk_test_x"})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, _ = run_action(mod, "pay_get_payment", {
        "provider": "stripe", "payment_id": "pi/../evil"})
    assert not ok


def test_get_payment_mappings(mod):
    mod.CTX = FakeCtx(secrets={
        "stripe_token": "sk_test_x",
        "yookassa_creds": json.dumps({"shop_id": "1", "secret_key": "k"}),
        "cloudpayments_creds": json.dumps({"public_id": "p", "api_secret": "s"}),
    })
    seen = []

    def handler(n, call):
        seen.append(call)
        return 200, json.dumps({"id": "x"})

    install_transport(mod, handler)
    run_action(mod, "pay_get_payment", {"provider": "stripe", "payment_id": "pi_1"})
    assert urlparse(seen[-1]["url"]).path == "/v1/payment_intents/pi_1"
    run_action(mod, "pay_get_payment", {"provider": "yookassa", "payment_id": "2c3e-aa"})
    assert urlparse(seen[-1]["url"]).path == "/v3/payments/2c3e-aa"
    run_action(mod, "pay_get_payment", {"provider": "cloudpayments", "payment_id": "777"})
    assert urlparse(seen[-1]["url"]).path == "/payments/find" and \
        json.loads(seen[-1]["body"]) == {"PaymentId": "777"}


def test_secret_masking_in_details(mod):
    mod.CTX = FakeCtx(secrets={"stripe_token": "sk_live_SECRETKEY123"})
    install_transport(mod, lambda n, c: (200, "{}"))
    ok, detail, run_ctx = run_action(mod, "pay_call", {
        "provider": "stripe", "method": "GET", "path": "v1/balance"})
    combined = detail + json.dumps(run_ctx.get("payments", {}))
    assert "sk_live_SECRETKEY123" not in combined


def test_cloudpayments_401_is_auth_failure(mod):
    mod.CTX = FakeCtx(secrets={"cloudpayments_creds": json.dumps(
        {"public_id": "p", "api_secret": "bad"})})
    install_transport(mod, lambda n, c: (401, "{}"))
    ok, detail, _ = run_action(mod, "pay_test", {"provider": "cloudpayments"})
    assert not ok and "HTTP 401" in detail


def _pem_body() -> str:
    """The base64 body of the bundled TEST key (kept here, not on disk)."""
    return _TEST_PEM_BODY


# the bundled TEST-ONLY key (kept inline, never on disk, never shipped elsewhere)
_TEST_PEM_BODY = "MIICWgIAAoGAeAqEW/hYgkTbaKzxpqarJ0RdORQDDZIbvxQs+xAwT84NUQ0MaCz/ZDKEMUoqVk48\n" "h2ft2qbvAa+hYbYa+unkWKcZ+qPpUTsUL9kFOsHmIzakDoqt5oDcwVLBeWT4XhGSEa8g8N0xAOpf\n" "xNWBUO9oqDMbOmyP41TPfxgIIW2KiF8CAwEAAQKBgDT/P6xzGnB5Af1WzWFsGAhAEIBQq4BkT0ev\n" "GqTFYu7447wy7JVZuG9+Ngqk2cg8xlBpvANazA6Mgc1n3sWEWcGFJ+a7/NZgYrEgkAoglObS//7d\n" "T1QN2KSqR5VYZyk5xY2Tp43L/JzdU+h+lzZlBnmDscA3Ih1DVzVCNAzIDqGBAkEAlIAwSSoNDScU\n" "cSNuJKdBFbsSuqJJpXEPqbZbZVGaG68Kf6QvVYyY3HRZqk6LAzlssnVgzeuZQLV1ZL/iAb3z4QJB\n" "AM7wQFlDtqh5s6Dr/Fnetr19ZYOCx4u7Xz6V3tf90AnJjWmW04MycLU9qyszb9UH+qo4kFXE3Pkl\n" "urIDpsd8BD8CQBBthenyHvN/iUFi3AJuBkMzKMVAwsjskwEBTWcN+fBqEs1ACoR6Q0bQEENI4RQA\n" "PEgZuBXPpGqGKHB20bfDncECQQCd43sFYH+2DZ07M7KHk0DUVR+l9ptvhpfF9a1gGPyo6wolPPnG\n" "iS6rahD2VjmGTZ84Tw35EsoSonHOrrCKVZobAkB92o4dQIuk+hDQrkYjV7e+55s2x/mC5BnsH83E\n" "KxQ2X+DKTFTSd4zpP46j4Gsl8vI6c8SPj1W0oxa/u7VRmfZO\n"
