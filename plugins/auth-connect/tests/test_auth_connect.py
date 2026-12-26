"""Offline tests for auth-connect (no kernel, no network).

A real RSA-2048 test key is bundled; the suite signs tokens with
pure-python RSASSA-PKCS1-v1_5 and verifies them through the plugin's
own stdlib RS256 path against a canned JWKS.
"""
import base64
import hashlib
import importlib.util
import json
import pathlib
import sys
import time

import pytest
import yaml

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "plugin.py"
sys.path.insert(0, PLUGIN_DIR.parent.parent)

# bundled RSA-2048 TEST key (offline only — never used in production)
TEST_KID = "test-key-1"
TEST_N_B64 = ("tkm4RMpkQxA3Y830SgglH0mIDVE5fpXYTh7LSZYv5kP4UKWfIApGTsjZ5p4"
              "HOlaCanUtk_2G6voqI15ecnXhpQuPoahURp1zdorUAsB4rlwzBcCcNKIEi0"
              "YIHIWyi9rMsEP1iXC1Ot56VaQO5lkhE6yYPyZL47TnpILcAJM1UJR0XZRL"
              "NYAxE1Jl2taAhllgcfZ9lnk7vyYvASeFvjsaZ086EWhSni8UpzVSY53UOI"
              "7MDWEUkqqcIwswSXKCWoVPYjp4wqzXGRoHMOGTPqg_52sbGO8Hn2PRgFeV"
              "DshaYh9lI0w23xVBcrQcu15hLyVF5gzGUFjwNXRGI1UjfbUQqQ")
TEST_D_B64 = ("Akx8Mkviq96Mco5wBRzW99ylWMKA7ZMO95POVmkxMxaTs5zxXIXlykvpx"
              "Ps21gx3BaNOcU0TbfQ8mZY55Jz8Tzr7jq2VgH14Ui5XpsA7jDp-yF4Jxa"
              "5KFnOuvm7D6EGq7qTVUz60gvHcgwJThn17d3sVryOddeJ70qGsi8pPdA9"
              "GUpxO39WlL0zK2CPvzCvXx6Xm_xMlsNmZ7f-hJAlF5hCVxBB1_WJhn4zf"
              "njm7tYHNpFkFR64sLMGIpqe6ATcrBizZrwwpUufXC4EnGyQURDswrBVTy"
              "FPDTumCRsPCKWOg_-vqO4aMhok1Mmsw7otWtO8CtdIw2XquMMtcqJ5HgQ")
TEST_E_B64 = "AQAB"
DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64u_decode(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _int_of(b64: str) -> int:
    return int.from_bytes(_b64u_decode(b64), "big")


TEST_N = _int_of(TEST_N_B64)
TEST_D = _int_of(TEST_D_B64)
TEST_E = _int_of(TEST_E_B64)


def rs256_sign(message: bytes) -> bytes:
    k = (TEST_N.bit_length() + 7) // 8
    digest_info = DIGEST_INFO + hashlib.sha256(message).digest()
    em = (b"\x00\x01" + b"\xff" * (k - 3 - len(digest_info))
          + b"\x00" + digest_info)
    return pow(int.from_bytes(em, "big"), TEST_D, TEST_N).to_bytes(k, "big")


def mint_token(header=None, claims=None, sign=True, kid=TEST_KID):
    hdr = {"alg": "RS256", "typ": "JWT", "kid": kid}
    hdr.update(header or {})
    cls = dict(claims)
    signing_input = (_b64u_encode(json.dumps(hdr, separators=(",", ":"))
                                  .encode()) + "." +
                     _b64u_encode(json.dumps(cls, separators=(",", ":"))
                                  .encode()))
    if sign:
        sig = _b64u_encode(rs256_sign(signing_input.encode()))
    else:
        sig = _b64u_encode(b"\x00" * 256)
    return f"{signing_input}.{sig}"


def good_claims(now=None, **over):
    base = {
        "iss": "https://accounts.google.com",
        "aud": "my-web-app.apps.googleusercontent.com",
        "sub": "110169484474386275338",
        "email": "person@example.com",
        "exp": int((now or time.time()) + 600),
        "iat": int(now or time.time()),
    }
    base.update(over)
    return base


TEST_JWKS = {"keys": [
    {"kty": "RSA", "kid": TEST_KID, "use": "sig", "alg": "RS256",
     "n": TEST_N_B64, "e": TEST_E_B64},
    {"kty": "RSA", "kid": "second-key", "use": "sig", "alg": "RS256",
     "n": TEST_N_B64, "e": TEST_E_B64},   # same n/e, other kid
]}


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
        raise AssertionError("auth-connect needs NO secrets")

    def event_emit(self, name, data=None):
        self.events.append((name, data or {}))


class FakeTransport:
    def __init__(self, status=200, text=None):
        self.status = status
        self.text = text if text is not None else json.dumps(TEST_JWKS)
        self.calls = []

    def __call__(self, method, url, headers=None, params=None, body=None):
        self.calls.append({"method": method, "url": url,
                           "headers": dict(headers or {})})
        return self.status, self.text


@pytest.fixture()
def mod():
    return load_module(f"tarelgo_auth_connect_test_{id(object())}")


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
    assert m["name"] == "auth-connect"
    assert m["default_on"] is False and m["on_failure"] == "fail-open"
    assert {a["name"] for a in m["actions"]} == {
        "auth_providers", "auth_jwks", "auth_verify_id_token",
        "auth_decode_claims"}
    assert m["permissions"]["secrets"] == []
    assert set(m["permissions"]["network"]) == {
        "www.googleapis.com", "appleid.apple.com"}
    assert "custom.auth.refused" in (m.get("events") or [])


def test_catalog_audience_requirements(mod):
    run_ctx = {"vars": {}}
    mod.CTX = FakeCtx()
    ok, detail = mod.action_auth_providers({}, run_ctx)
    assert ok and "2 providers" in detail
    catalog = run_ctx["vars"]["auth"]["providers"]
    assert catalog["google"]["aud_config"] == "google_aud"
    assert "Services ID" in catalog["apple"]["aud_format"]


def test_verify_ok_path(mod):
    ctx = FakeCtx(config={"google_aud": "my-web-app.apps"
                                        ".googleusercontent.com"})
    transport = FakeTransport()
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    token = mint_token(claims=good_claims())
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, run_ctx)
    assert ok and "VERIFIED" in detail and "110169484474386275338" in detail
    stored = run_ctx["vars"]["auth"]
    assert stored["sub"] == "110169484474386275338"
    assert stored["email"] == "person@example.com"
    assert stored["claims"]["aud"] == "my-web-app.apps.googleusercontent.com"
    assert transport.calls[0]["url"] == ("https://www.googleapis.com/"
                                         "oauth2/v3/certs")


def test_verify_rejects_tampered_payload(mod):
    ctx = FakeCtx(config={"google_aud": "my-web-app.apps"
                                        ".googleusercontent.com"})
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    token = mint_token(claims=good_claims())
    header, payload, sig = token.split(".")
    claims = json.loads(_b64u_decode(payload))
    claims["sub"] = "9999"   # privilege escalation attempt
    evil_payload = _b64u_encode(json.dumps(claims, separators=(",", ":"))
                                .encode())
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": f"{header}.{evil_payload}.{sig}"},
        {})
    assert not ok and "signature does NOT verify" in detail
    assert ctx.events == [("custom.auth.refused",
                           {"plugin": "auth-connect"})]


def test_verify_rejects_alg_downgrade(mod):
    ctx = FakeCtx(config={"google_aud": "my-web-app.apps"
                                        ".googleusercontent.com"})
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    token = mint_token(header={"alg": "HS256"},
                       claims=good_claims())
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert not ok and "RS256" in detail
    token = mint_token(header={"alg": "none"}, claims=good_claims(),
                       sign=False)
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert not ok and "RS256" in detail


def test_verify_rejects_expired(mod):
    ctx = FakeCtx(config={"google_aud": "my-web-app.apps"
                                        ".googleusercontent.com"})
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    token = mint_token(claims=good_claims(exp=int(time.time()) - 3600))
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert not ok and "expired" in detail


def test_verify_requires_audience_config(mod, ctx):
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    token = mint_token(claims=good_claims())
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert not ok and "google_aud" in detail and ctx.events


def test_verify_rejects_wrong_aud(mod):
    ctx = FakeCtx(config={"google_aud": "another-app.apps"
                                        ".googleusercontent.com"})
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    token = mint_token(claims=good_claims())
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert not ok and "aud" in detail
    # aud as a list containing the configured audience is fine
    ctx2 = FakeCtx(config={"google_aud": "my-web-app.apps"
                                         ".googleusercontent.com"})
    mod.CTX = ctx2
    token = mint_token(claims=good_claims(
        aud=["my-web-app.apps.googleusercontent.com", "other"]))
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert ok and "VERIFIED" in detail


def test_verify_rejects_wrong_issuer(mod):
    ctx = FakeCtx(config={"google_aud": "my-web-app.apps"
                                        ".googleusercontent.com"})
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    token = mint_token(claims=good_claims(iss="https://evil.example.com"))
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert not ok and "iss" in detail


def test_verify_apple_provider(mod):
    ctx = FakeCtx(config={"apple_aud": "com.example.services"})
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    claims = good_claims(iss="https://appleid.apple.com",
                         aud="com.example.services")
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "apple", "id_token": mint_token(claims=claims)}, {})
    assert ok and "apple identity VERIFIED" in detail


def test_verify_rejects_unknown_kid_and_no_kid(mod):
    ctx = FakeCtx(config={"google_aud": "my-web-app.apps"
                                        ".googleusercontent.com"})
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    token = mint_token(claims=good_claims(), kid="stale-key")
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert not ok and "current signing keys" in detail
    token = mint_token(claims=good_claims(), kid="")
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": token}, {})
    assert not ok and "kid" in detail


def test_verify_rejects_malformed_tokens(mod, ctx):
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": ""}, {})
    assert not ok and "empty" in detail
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": "a.b"}, {})
    assert not ok and "three-segment" in detail
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google", "id_token": "a;b.c.d"}, {})
    assert not ok and "three-segment" in detail
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "google",
         "id_token": "x" * 9000 + ".y.z"}, {})
    assert not ok and "8192" in detail
    ok, detail = mod.action_auth_verify_id_token(
        {"provider": "yahoo", "id_token": "a.b.c"}, {})
    assert not ok and "unknown provider" in detail


def test_decode_claims_is_unverified(mod):
    ctx = FakeCtx(config={"google_aud": "my-web-app.apps"
                                        ".googleusercontent.com"})
    mod.CTX = ctx
    mod._http_request = FakeTransport()
    # unsigned garbage signature still decodes — that is the point
    token = mint_token(claims=good_claims(), sign=False)
    run_ctx = {"vars": {}}
    ok, detail = mod.action_auth_decode_claims(
        {"provider": "google", "id_token": token}, run_ctx)
    assert ok and "UNVERIFIED" in detail
    assert run_ctx["vars"]["auth"]["unverified"] is True


def test_jwks_listing(mod):
    ctx = FakeCtx()
    transport = FakeTransport()
    run_ctx = {"vars": {}}
    mod.CTX = ctx
    mod._http_request = transport
    ok, detail = mod.action_auth_jwks({"provider": "google"}, run_ctx)
    assert ok and "2 RSA signing key(s)" in detail
    keys = run_ctx["vars"]["auth"]["keys"]
    assert keys[0]["kid"] == TEST_KID and keys[0]["bits"] == 2048
    ok, detail = mod.action_auth_jwks({"provider": "google"}, {})
    assert ok and "publishes 2 RSA signing key(s)" in detail


def test_no_secrets_by_design(mod):
    assert not hasattr(mod, "_secret_text")


def test_lifecycle_and_caps(mod):
    assert mod.RESPONSE_TEXT_CAP == 20480
    assert mod.TIMEOUT_S == 25.0
    assert mod.MAX_TOKEN_CHARS == 8192
    assert mod.DEFAULT_CLOCK_SKEW_S == 60
