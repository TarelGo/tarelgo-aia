# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — payments-connect: six payment providers behind one bridge.

The integrations wave, payments edition. Instead of six near-identical
plugins each carrying its own auth plumbing, ONE plugin owns the payments
category and every provider is an adapter row in PROVIDERS:

    Stripe        private secret key (Bearer), form-encoded bodies
    PayPal        REST OAuth2 (client credentials -> access token, cached)
    YooKassa      HTTP basic shopId:secretKey, Idempotence-Key on writes
    Razorpay      HTTP basic key_id:key_secret
    CloudPayments HTTP basic PublicId:ApiSecret
    Alipay        RSA2 — SHA256withRSA request signing (PKCS#1 v1.5,
                  implemented with the STANDARD LIBRARY `pow`, no crypto
                  dependencies; the merchant private key is parsed from
                  PKCS#1 / PKCS#8 PEM in the plugin secret)

Actions (all return (ok, detail), never raise):
    pay_providers      the catalog + the exact secret format per provider
    pay_test           cheap authenticated ping (auth check only)
    pay_call           generic bridge to any documented endpoint
    pay_create_payment pre-mapped "create" per provider (Stripe payment
                       intents, PayPal checkout orders, YooKassa payments,
                       Razorpay orders, CloudPayments card charge, Alipay
                       trade.create)
    pay_get_payment    pre-mapped status fetch per provider

Security posture:
  - https ONLY on the fixed vendor hosts; the admin-provisioned Alipay
    gateway must be https AND under alipay.com / alipaydev.com;
  - secrets never leave the Fernet store except into the auth header /
    signature material and never appear in details, logs or events;
  - paths are whitelisted (charset regex, no ".."), methods whitelisted,
    outbound bodies and inbound answers are capped, payment ids validated;
  - OAuth tokens are cached in-process only (never persisted, never
    logged) and expire 60 s early;
  - every refusal (unknown provider, missing or malformed credentials,
    bad id) is audited as custom.payments.refused.

WeChat Pay is deliberately NOT covered: its v3 protocol requires
certificate rotation and platform-certificate verification that do not fit
a token-less bridge safely — use mcp-bridge with a dedicated WeChat Pay
server instead.
"""
import base64
import hashlib
import json
import re
import secrets as _pysecrets
import threading
import time
import uuid
from urllib.parse import quote, urlencode, urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-payments-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480        # same cap the kernel uses for ctx.http()
MAX_BODY_BYTES = 64 * 1024       # outbound body cap
DETAIL_TEXT_CAP = 160
TOKEN_EARLY_EXPIRY_S = 60

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_PATH_RE = re.compile(r"^[A-Za-z0-9_./:$-]{0,300}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,79}$")
_CURRENCY_RE = re.compile(r"^[A-Za-z]{3}$")

# PKCS#1 DigestInfo prefix for SHA-256 (RFC 8017 §9.2 note 1)
_SHA256_DIGESTINFO = bytes.fromhex(
    "3031300d060960864801650304020105000420")

PROVIDERS = {
    "stripe": {
        "label": "Stripe", "cred": "plain", "secret": "stripe_token",
        "format": "private secret key as plain text (sk_live_... / sk_test_...; "
                  "Bearer auth, form-encoded bodies)",
        "base": "https://api.stripe.com",
        "test": ("GET", "v1/balance", {}),
    },
    "paypal": {
        "label": "PayPal REST", "cred": "json",
        "cred_keys": ("client_id", "client_secret", "env"),
        "format": '{"client_id": "...", "client_secret": "...", "env": "live" | "sandbox"}',
        "secret": "paypal_creds",
        "test": ("POST", "v1/oauth2/token", {}),
    },
    "yookassa": {
        "label": "ЮKassa (YooKassa)", "cred": "json",
        "cred_keys": ("shop_id", "secret_key"),
        "format": '{"shop_id": "123456", "secret_key": "live_..."}  (HTTP basic, '
                  'Idempotence-Key on every write)',
        "secret": "yookassa_creds", "base": "https://api.yookassa.ru/v3",
        "test": ("GET", "payments", {"limit": "1"}),
    },
    "razorpay": {
        "label": "Razorpay", "cred": "json",
        "cred_keys": ("key_id", "key_secret"),
        "format": '{"key_id": "rzp_live_...", "key_secret": "..."}  (HTTP basic)',
        "secret": "razorpay_creds", "base": "https://api.razorpay.com/v1",
        "test": ("GET", "payments", {"count": "1"}),
    },
    "cloudpayments": {
        "label": "CloudPayments", "cred": "json",
        "cred_keys": ("public_id", "api_secret"),
        "format": '{"public_id": "...", "api_secret": "..."}  (HTTP basic)',
        "secret": "cloudpayments_creds", "base": "https://api.cloudpayments.ru",
        "test": ("POST", "payments/find", {"PaymentId": "0"}),
    },
    "alipay": {
        "label": "Alipay (RSA2)", "cred": "json",
        "cred_keys": ("app_id", "private_key"),
        "format": '{"app_id": "2021000...", "private_key": "-----BEGIN ... PRIVATE '
                  'KEY-----\\n...\\n-----END ... PRIVATE KEY-----", '
                  '"gateway": "https://openapi.alipay.com/gateway.do" (optional)}',
        "secret": "alipay_creds", "base": None,
        "test": ("POST", "", {}),
    },
}

JSON_SECRET_PROVIDERS = tuple(k for k, v in PROVIDERS.items()
                              if v["cred"] == "json")

# --------------------------------------------------- PayPal token cache
# (provider, creds fingerprint) -> (access_token, expires_at epoch)
_TOKENS: dict[tuple[str, str], tuple[str, float]] = {}
_TOKENS_LOCK = threading.Lock()


class _Refused(Exception):
    """A loud, auditable refusal — caught by the action wrapper."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ------------------------------------------------------------------ helpers
def _int_or(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return str(CTX.config(key) or default)
    except Exception:  # noqa: BLE001 — unset config falls back
        return default


def _store(run_ctx: dict, payload: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["payments"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.payments.refused", {"plugin": "payments-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _valid_https_url(url: str, what: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        raise _Refused(f"{what} must start with https:// (got {url[:60]!r})")
    host = (parsed.hostname or "").lower()
    if not _HOST_RE.match(host):
        raise _Refused(f"{what} host is not a valid hostname (got {host[:60]!r})")
    if parsed.username or parsed.password:
        raise _Refused(f"{what} must not embed credentials in the URL")
    return url.rstrip("/")


def _alipay_gateway(creds: dict) -> str:
    url = _valid_https_url(
        str(creds.get("gateway") or "https://openapi.alipay.com/gateway.do").strip(),
        "alipay gateway")
    host = (urlparse(url).hostname or "").lower()
    ok = host in ("alipay.com", "alipaydev.com") or \
        host.endswith(".alipay.com") or host.endswith(".alipaydev.com")
    if not ok:
        raise _Refused("alipay gateway must be a host under alipay.com or "
                       f"alipaydev.com (got {host[:60]!r})")
    return url


def _validate_path(path: str) -> str:
    clean = str(path or "").strip().lstrip("/")
    if ".." in clean or "\\" in clean or "%" in clean:
        raise _Refused("path contains forbidden characters (.., backslash, %)")
    if not _PATH_RE.match(clean):
        raise _Refused(f"path has characters outside the allowlist: {clean[:80]!r}")
    return clean


def _validate_id(value: str, what: str = "id") -> str:
    clean = str(value or "").strip()
    if not _ID_RE.match(clean):
        raise _Refused(f"{what} has characters outside the allowlist: "
                       f"{clean[:60]!r}")
    return clean


def _validate_currency(value: str) -> str:
    clean = str(value or "").strip().upper()
    if not _CURRENCY_RE.match(clean):
        raise _Refused(f"currency must be a 3-letter ISO code (got {clean[:20]!r})")
    return clean


# ---------------------------------------------------------------- RSA (Alipay)
def _der_read(buffer: bytes, pos: int) -> tuple[int, bytes, int]:
    """Read one ASN.1 TLV at pos -> (tag, value, next_pos). Definite-length
    form only (keys are DER-encoded, which never uses indefinite lengths)."""
    tag = buffer[pos]
    pos += 1
    length = buffer[pos]
    pos += 1
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 4:
            raise _Refused("private key DER has an unsupported length field")
        length = int.from_bytes(buffer[pos:pos + n], "big")
        pos += n
    value = buffer[pos:pos + length]
    if len(value) != length:
        raise _Refused("private key DER is truncated")
    return tag, value, pos + length


def _der_ints(buffer: bytes) -> list[int]:
    """All INTEGERs of a flat TLV stream (a SEQUENCE's CONTENT, already
    unwrapped by the caller)."""
    ints: list[int] = []
    pos = 0
    while pos < len(buffer):
        tag, value, pos = _der_read(buffer, pos)
        if tag == 0x02:
            ints.append(int.from_bytes(value, "big"))
    return ints


def _parse_private_pem(pem: str) -> tuple[int, int]:
    """-> (n, d) from a PKCS#1 or PKCS#8 PEM RSA private key (stdlib only)."""
    raw = "".join(line for line in pem.strip().splitlines()
                  if "-----" not in line).strip()
    if not raw:
        raise _Refused("private_key has no PEM body")
    try:
        der = base64.b64decode(raw, validate=True)
    except Exception:  # noqa: BLE001 — malformed base64
        raise _Refused("private_key is not valid PEM base64") from None
    tag, value, _ = _der_read(der, 0)
    if tag != 0x30:
        raise _Refused("private key DER does not start with a SEQUENCE")
    # PKCS#1 first (a flat SEQUENCE of INTEGERs); both PKCS#1 and PKCS#8
    # start with INTEGER 0, so the INTEGER count is the real discriminator.
    ints = _der_ints(value)
    if len(ints) < 4:
        # PKCS#8: SEQUENCE { INTEGER 0, SEQUENCE algid, OCTET STRING body }
        pos = 0
        found = None
        while pos < len(value):
            tag2, val2, pos = _der_read(value, pos)
            if tag2 == 0x04:
                found = val2
                break
        if found is None:
            raise _Refused("private key carries no RSAPrivateKey body")
        tag3, val3, _ = _der_read(found, 0)
        if tag3 != 0x30:
            raise _Refused("PKCS#8 body is not an RSAPrivateKey SEQUENCE")
        ints = _der_ints(val3)
    if len(ints) < 4:
        raise _Refused("RSAPrivateKey needs at least version, n, e, d")
    n, d = ints[1], ints[3]
    if n <= 0 or d <= 0 or d >= n:
        raise _Refused("RSAPrivateKey numbers are out of range")
    return n, d


def _rsa_sha256_sign(message: bytes, n: int, d: int) -> bytes:
    """RSASSA-PKCS1-v1_5 SIGN with SHA-256 (RFC 8017 §8.2.1), stdlib only:
    EMSA-PKCS1-v1_5 padding, then the raw RSA private op is `pow(m, d, n)`."""
    k = (n.bit_length() + 7) // 8
    t = _SHA256_DIGESTINFO + hashlib.sha256(message).digest()
    if k < len(t) + 11:
        raise _Refused("RSA key is too small for a SHA-256 signature")
    ps = b"\xff" * (k - len(t) - 3)
    em = b"\x00\x01" + ps + b"\x00" + t
    sig = pow(int.from_bytes(em, "big"), d, n)
    return sig.to_bytes(k, "big")


# ------------------------------------------------------------- credentials
def _secret_raw(secret_name: str) -> str:
    try:
        raw = CTX.secret(secret_name) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    return raw.strip()


def _creds(provider: str):
    """-> plain token (str) or JSON creds (dict); raises _Refused."""
    spec = PROVIDERS[provider]
    raw = _secret_raw(spec["secret"])
    if not raw:
        raise _Refused(f"secret '{spec['secret']}' is empty — set it on the Plugins page")
    if spec["cred"] == "plain":
        return raw
    try:
        data = json.loads(raw)
    except ValueError:
        raise _Refused(f"secret '{spec['secret']}' must be JSON: {spec['format']}") from None
    if not isinstance(data, dict):
        raise _Refused(f"secret '{spec['secret']}' must be a JSON object: {spec['format']}")
    missing = [k for k in spec["cred_keys"] if not str(data.get(k) or "").strip()]
    if missing:
        raise _Refused(f"secret '{spec['secret']}' misses {missing} — format: {spec['format']}")
    return data


# ------------------------------------------------------- per-provider glue
def _paypal_env(creds: dict) -> str:
    env = str(creds.get("env") or "live").strip().lower()
    if env not in ("live", "sandbox"):
        raise _Refused("paypal env must be 'live' or 'sandbox'")
    return env


def _paypal_base(creds: dict) -> str:
    return ("https://api-m.paypal.com" if _paypal_env(creds) == "live"
            else "https://api-m.sandbox.paypal.com")


def _alipay_timestamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(time.time() + 8 * 3600))


def _alipay_signed_body(creds: dict, method: str, biz_content: dict,
                        notify_url: str = "") -> str:
    n, d = _parse_private_pem(str(creds["private_key"]))
    params = {
        "app_id": str(creds["app_id"]),
        "method": str(method),
        "charset": "utf-8",
        "sign_type": "RSA2",
        "timestamp": _alipay_timestamp(),
        "version": "1.0",
    }
    if biz_content:
        params["biz_content"] = json.dumps(biz_content,
                                           ensure_ascii=False,
                                           separators=(",", ":"))
    if notify_url:
        params["notify_url"] = notify_url
    sign_content = "&".join(
        f"{k}={v}" for k, v in sorted(params.items()) if str(v) != "")
    signature = base64.b64encode(
        _rsa_sha256_sign(sign_content.encode("utf-8"), n, d)).decode()
    params["sign"] = signature
    return urlencode(params, quote_via=quote)


def _base_url(provider: str, creds) -> str:
    spec = PROVIDERS[provider]
    if provider == "paypal":
        return _paypal_base(creds)
    if provider == "alipay":
        return _alipay_gateway(creds)
    return str(spec["base"])


def _fingerprint(creds) -> str:
    """Stable, secret-free cache key (never the secret itself)."""
    material = creds if isinstance(creds, str) else json.dumps(creds, sort_keys=True)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


# ------------------------------------------------------------------- auth
def _paypal_token(creds: dict) -> str:
    key = ("paypal", _fingerprint(creds))
    now = time.time()
    with _TOKENS_LOCK:
        cached = _TOKENS.get(key)
        if cached and cached[1] > now:
            return cached[0]
    basic = base64.b64encode(
        f"{creds['client_id']}:{creds['client_secret']}".encode()).decode()
    status, text = _http_request(
        "POST", f"{_paypal_base(creds)}/v1/oauth2/token",
        headers={"Authorization": f"Basic {basic}",
                 "Accept": "application/json"},
        body=urlencode({"grant_type": "client_credentials"}).encode(),
        form=True)
    parsed = _parse_json(text)
    token = parsed.get("access_token") if isinstance(parsed, dict) else None
    ttl = _int_or(parsed.get("expires_in") if isinstance(parsed, dict) else 0, 0)
    if status < 200 or status >= 300 or not token:
        raise _Refused(f"paypal OAuth token request failed (HTTP {status}) — "
                       "check client_id / client_secret")
    with _TOKENS_LOCK:
        _TOKENS[key] = (token, now + max(ttl - TOKEN_EARLY_EXPIRY_S, 30))
    return token


def _auth_headers(provider: str, creds, method: str, url: str,
                  params: dict) -> tuple[dict, dict]:
    """-> (headers, params) with the provider auth merged in. Alipay signs
    the whole form body inside _api_call instead of a header."""
    headers = {"Accept": "application/json"}
    if provider == "stripe":
        return {**headers, "Authorization": f"Bearer {creds}"}, params
    if provider == "paypal":
        token = _paypal_token(creds)
        return {**headers, "Authorization": f"Bearer {token}"}, params
    if provider == "yookassa":
        basic = base64.b64encode(
            f"{creds['shop_id']}:{creds['secret_key']}".encode()).decode()
        return {**headers, "Authorization": f"Basic {basic}"}, params
    if provider == "razorpay":
        basic = base64.b64encode(
            f"{creds['key_id']}:{creds['key_secret']}".encode()).decode()
        return {**headers, "Authorization": f"Basic {basic}"}, params
    if provider == "cloudpayments":
        basic = base64.b64encode(
            f"{creds['public_id']}:{creds['api_secret']}".encode()).decode()
        return {**headers, "Authorization": f"Basic {basic}"}, params
    return headers, params   # alipay — auth travels in the signed body


# ------------------------------------------------------------ HTTP bridge
def _http_request(method: str, url: str, headers: dict | None = None,
                  params: dict | None = None, body: bytes | None = None,
                  form: bool = False) -> tuple[int, str]:
    """THE network door — tests monkeypatch exactly this function."""
    request_headers = dict(headers or {})
    if form and body is not None:
        request_headers.setdefault(
            "Content-Type", "application/x-www-form-urlencoded")
    with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False,
                      headers={"User-Agent": USER_AGENT}) as client:
        response = client.request(method, url, headers=request_headers,
                                  params=params or {}, content=body)
    return int(response.status_code), response.text[:RESPONSE_TEXT_CAP]


def _api_call(provider: str, method: str, path: str, params: dict | None = None,
              data=None, creds=None) -> tuple[bool, int, str]:
    """One HTTP exchange against the provider. -> (ok, status, text)."""
    method = str(method or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = _validate_path(path)
    creds = creds if creds is not None else _creds(provider)
    base = _base_url(provider, creds)
    call_params = {str(k): str(v) for k, v in (params or {}).items()}
    body: bytes | None = None
    form = False
    headers = {"Accept": "application/json"}
    if provider == "alipay":
        if method != "POST":
            raise _Refused("alipay is form-encoded POST only")
        if clean_path:
            raise _Refused("alipay uses the single gateway endpoint — pass the "
                           "API method inside params.data (e.g. "
                           "{'method': 'alipay.trade.query', 'biz_content': {...}})")
        call_data = data if isinstance(data, dict) else {}
        api_method = str(call_data.get("method") or "").strip()
        if not re.match(r"^alipay\.[a-z0-9.]{3,80}$", api_method):
            raise _Refused("alipay params.data.method must look like "
                           "'alipay.trade.query'")
        biz = call_data.get("biz_content")
        if biz is not None and not isinstance(biz, dict):
            raise _Refused("alipay biz_content must be a JSON object")
        notify = str(call_data.get("notify_url") or "")[:200]
        body = _alipay_signed_body(creds, api_method,
                                   biz if isinstance(biz, dict) else {},
                                   notify_url=notify).encode()
        form = True
        url = base
    else:
        url = f"{base}/{clean_path}" if clean_path else base
        headers, call_params = _auth_headers(provider, creds, method,
                                             url, call_params)
        if data is not None:
            if not isinstance(data, dict):
                raise _Refused("data must be a JSON object (dict)")
            if provider == "stripe":
                flat: dict[str, str] = {}
                for key, value in data.items():
                    if isinstance(value, dict):
                        for inner, iv in value.items():
                            flat[f"{key}[{inner}]"] = str(iv)
                    elif isinstance(value, list):
                        for index, item in enumerate(value):
                            flat[f"{key}[{index}]"] = str(item)
                    else:
                        flat[str(key)] = str(value)
                body = urlencode(flat).encode()
                form = True
            else:
                body = json.dumps(data).encode()
                if len(body) > MAX_BODY_BYTES:
                    raise _Refused(f"JSON body is {len(body)} bytes — cap is {MAX_BODY_BYTES}")
                headers = {**headers, "Content-Type": "application/json"}
        if provider == "yookassa" and method == "POST":
            headers = {**headers,
                       "Idempotence-Key": str(uuid.uuid4())}
    status, text = _http_request(method, url, headers=headers,
                                 params=call_params, body=body, form=form)
    return 200 <= status < 300, status, text


def _run(provider: str, method: str, path: str, params=None, data=None
         ) -> tuple[bool, int, str]:
    return _api_call(provider, method, path, params=params, data=data)


# ----------------------------------------------------------------- output
def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _extract_id(parsed) -> str:
    if isinstance(parsed, dict):
        for key in ("id", "uuid", "Id", "payment_id"):
            if parsed.get(key) is not None:
                return str(parsed[key])[:64]
        for key in ("data", "result", "response"):
            value = parsed.get(key)
            if isinstance(value, dict) and value.get("id") is not None:
                return str(value["id"])[:64]
            if isinstance(value, list) and value and isinstance(value[0], dict) \
                    and value[0].get("id") is not None:
                return str(value[0]["id"])[:64]
    return ""


def _finish(run_ctx: dict, ok: bool, provider: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    parsed = _parse_json(text)
    _store(run_ctx, {"provider": provider, "what": what, "ok": ok,
                     "status": status, "json": parsed, "text": text[:4096]})
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"payments_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_pay_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {}
    for pid, spec in PROVIDERS.items():
        catalog[pid] = {
            "label": spec["label"],
            "secret": spec["secret"],
            "secret_format": spec["format"],
        }
    _store(run_ctx, {"providers": catalog})
    return True, (f"payments_connect: {len(catalog)} payment providers available "
                  f"({', '.join(sorted(catalog))}) -> {{payments.providers}}")


def action_pay_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"payments_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        if provider == "alipay":
            ok, status, text = _run(provider, "POST", "", data={
                "method": "alipay.trade.query",
                "biz_content": {"out_trade_no": f"ping-{_pysecrets.token_hex(6)}"},
            })
        elif provider == "paypal":
            ok, status, text = _run(provider, "POST", "v1/oauth2/token",
                                    data=None)
        elif provider == "cloudpayments":
            ok, status, text = _run(provider, "POST", "payments/find",
                                    data={"PaymentId": 0})
        else:
            method, path, extra = PROVIDERS[provider]["test"]
            ok, status, text = _run(provider, method, path, params=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"payments_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"payments_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, "test")
    return ok_detail, detail


def action_pay_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"payments_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    method = str(params.get("method") or "GET")
    path = str(params.get("path") or "")
    call_params = params.get("params") if isinstance(params.get("params"), dict) else None
    data = params.get("data") if isinstance(params.get("data"), dict) else None
    try:
        ok, status, text = _run(provider, method, path, params=call_params, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"payments_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"payments_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"{method} {path[:60]}" if path else "gateway call")
    return ok_detail, detail


def action_pay_create_payment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"payments_connect: unknown provider {provider[:40]!r}"
    data = params.get("data")
    if not isinstance(data, dict) or not data:
        return False, "payments_connect: 'data' must be a non-empty JSON object"
    try:
        if provider == "stripe":
            ok, status, text = _run(provider, "POST", "v1/payment_intents",
                                    data=data)
        elif provider == "paypal":
            order = dict(data)
            order.setdefault("intent", "CAPTURE")
            ok, status, text = _run(provider, "POST", "v2/checkout/orders",
                                    data=order)
        elif provider == "yookassa":
            amount = data.get("amount") if isinstance(data.get("amount"), dict) \
                else None
            if not amount and "value" in data:
                amount = {"value": data.get("value"),
                          "currency": _validate_currency(
                              str(data.get("currency") or "RUB"))}
                data = {**{k: v for k, v in data.items()
                           if k not in ("value", "currency")},
                        "amount": amount}
            ok, status, text = _run(provider, "POST", "payments", data=data)
        elif provider == "razorpay":
            if data.get("amount") is None:
                return False, "payments_connect: razorpay create needs data.amount"
            order = dict(data)
            order.setdefault("currency", "INR")
            ok, status, text = _run(provider, "POST", "orders", data=order)
        elif provider == "cloudpayments":
            ok, status, text = _run(provider, "POST", "payments/cards/charge",
                                    data=data)
        else:   # alipay
            biz = dict(data)
            biz.setdefault("out_trade_no", f"aia-{_pysecrets.token_hex(8)}")
            ok, status, text = _run(provider, "POST", "", data={
                "method": "alipay.trade.create",
                "biz_content": biz,
            })
    except _Refused as refused:
        _emit_refused()
        return False, f"payments_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"payments_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                "create payment")
    parsed = _parse_json(text)
    new_id = _extract_id(parsed) if ok_detail else ""
    if new_id:
        try:
            run_ctx.setdefault("vars", {}).setdefault("payments", {})["payment_id"] = new_id
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — new payment id {new_id}"
    return ok_detail, detail


def action_pay_get_payment(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"payments_connect: unknown provider {provider[:40]!r}"
    payment_id = str(params.get("payment_id") or "").strip()
    if not payment_id:
        return False, "payments_connect: 'payment_id' is required"
    try:
        if provider == "stripe":
            ok, status, text = _run(provider, "GET",
                                    f"v1/payment_intents/{_validate_id(payment_id)}")
        elif provider == "paypal":
            ok, status, text = _run(provider, "GET",
                                    f"v2/checkout/orders/{_validate_id(payment_id)}")
        elif provider == "yookassa":
            ok, status, text = _run(provider, "GET",
                                    f"payments/{_validate_id(payment_id)}")
        elif provider == "razorpay":
            ok, status, text = _run(provider, "GET",
                                    f"payments/{_validate_id(payment_id)}")
        elif provider == "cloudpayments":
            clean = _validate_id(payment_id, "PaymentId")
            ok, status, text = _run(provider, "POST", "payments/find",
                                    data={"PaymentId": clean})
        else:   # alipay
            biz: dict = {"out_trade_no": payment_id[:64]}
            if re.match(r"^\d{16,32}$", payment_id):
                biz = {"trade_no": payment_id[:64]}
            ok, status, text = _run(provider, "POST", "", data={
                "method": "alipay.trade.query", "biz_content": biz})
    except _Refused as refused:
        _emit_refused()
        return False, f"payments_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"payments_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"get payment {payment_id[:40]}")
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "payments-connect ready — 6 payment providers behind one "
            "bridge; set per-provider secrets on the Plugins page (see pay_providers)")


def on_unload(ctx) -> None:
    ctx.log("info", "payments-connect unloaded")
