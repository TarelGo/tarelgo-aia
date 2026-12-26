# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — crm-connect: twelve CRMs behind one hardened REST bridge.

The user-ordered integrations wave. Instead of ten near-identical plugins
each carrying its own auth plumbing, ONE plugin owns the CRM category and
every provider is an adapter row in PROVIDERS:

    Salesforce    OAuth access token + your instance URL (JSON secret)
    HubSpot       private-app token (Bearer), https://api.hubapi.com
    Dynamics 365  OAuth access token + your instance URL (JSON secret)
    Zoho CRM      Zoho-oauthtoken header, DC domain via config
    Odoo          JSON-RPC /jsonrpc (url + db + login + api_key)
    Pipedrive     API token in the query string, https://api.pipedrive.com
    SugarCRM      OAuth access token + your instance URL (JSON secret)
    NetSuite      OAuth 1.0a token-based auth (HMAC-SHA256), SuiteTalk REST
    Freshsales    Token-token header, portal host in the JSON secret
    Insightly     HTTP basic (api key + ":"), pod via config
    Битрикс24     inbound webhook URL (auth in the URL), POST-only
    AmoCRM        Bearer OAuth token, API v4, array create payloads

Actions (all return (ok, detail), never raise):
    crm_providers     the catalog + the exact secret format per CRM
    crm_test          cheap authenticated ping endpoint
    crm_call          generic bridge to any documented endpoint
    crm_create_record pre-mapped create endpoint per provider
    crm_search        pre-mapped search endpoint per provider

Security posture:
  - https ONLY, on the fixed vendor hosts AND on the admin-provisioned
    instance URLs (validated with urlparse, no userinfo, hostname regex);
  - secrets never leave the Fernet store except into the auth header and
    never appear in details, logs or events;
  - paths are whitelisted (charset regex, no ".."), methods whitelisted,
    outbound JSON bodies capped at 64 KB, answers capped at 20 KB (the
    same cap the kernel uses for ctx.http());
  - every refusal (unknown provider, missing/broken secret, non-https
    target, bad path) emits custom.crm.refused — security-audit collects
    them — and returns (False, reason) instead of raising;
  - the network door is ONE function (_http_request) so tests can run the
    whole suite offline against canned answers.
"""
import base64
import hashlib
import hmac
import json
import re
import secrets as _pysecrets
import time
from urllib.parse import quote, urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-crm-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480        # same cap the kernel uses for ctx.http()
MAX_BODY_BYTES = 64 * 1024       # outbound JSON body cap
DETAIL_TEXT_CAP = 160

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_PATH_RE = re.compile(r"^[A-Za-z0-9_./:$-]{0,300}$")
_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.]{0,80}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
_ACCOUNT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")

PROVIDERS = {
    "salesforce": {
        "label": "Salesforce", "cred": "json",
        "cred_keys": ("access_token", "instance_url"),
        "format": '{"access_token": "...", "instance_url": "https://your-org.my.salesforce.com"}',
        "secret": "salesforce_creds", "prefix": "services/data/v60.0",
        "test": ("GET", "limits", {}),
    },
    "hubspot": {
        "label": "HubSpot", "cred": "plain", "secret": "hubspot_token",
        "format": "private-app token (pat-na1-...) as plain text",
        "base": "https://api.hubapi.com",
        "test": ("GET", "crm/v3/objects/contacts", {"limit": "1"}),
    },
    "dynamics": {
        "label": "Microsoft Dynamics 365", "cred": "json",
        "cred_keys": ("access_token", "instance_url"),
        "format": '{"access_token": "...", "instance_url": "https://your-org.crm.dynamics.com"}',
        "secret": "dynamics_creds", "prefix": "api/data/v9.2",
        "test": ("GET", "WhoAmI", {}),
    },
    "zoho": {
        "label": "Zoho CRM", "cred": "plain", "secret": "zoho_token",
        "format": "long-lived OAuth access token as plain text (Authorization: Zoho-oauthtoken <token>)",
        "base": None,   # from config zoho_api_domain, prefix /crm/v3
        "prefix": "crm/v3",
        "test": ("GET", "users", {}),
    },
    "odoo": {
        "label": "Odoo (JSON-RPC)", "cred": "json",
        "cred_keys": ("url", "db", "login", "api_key"),
        "format": '{"url": "https://erp.example.com", "db": "db-name", "login": "user", "api_key": "..."}',
        "secret": "odoo_creds",
        "test": ("GET", "", {}),
    },
    "pipedrive": {
        "label": "Pipedrive", "cred": "plain", "secret": "pipedrive_token",
        "format": "personal API token as plain text (sent as api_token query param)",
        "base": "https://api.pipedrive.com/v1",
        "test": ("GET", "users/me", {}),
    },
    "sugar": {
        "label": "SugarCRM", "cred": "json",
        "cred_keys": ("access_token", "instance_url"),
        "format": '{"access_token": "...", "instance_url": "https://your-sugar.example.com"}',
        "secret": "sugar_creds", "prefix": "rest/v11",
        "test": ("GET", "me", {}),
    },
    "netsuite": {
        "label": "NetSuite (SuiteTalk REST)", "cred": "json",
        "cred_keys": ("account", "consumer_key", "consumer_secret",
                      "token_id", "token_secret"),
        "format": '{"account": "1234567", "consumer_key": "...", "consumer_secret": "...", "token_id": "...", "token_secret": "..."}',
        "secret": "netsuite_creds", "prefix": "record/v1",
        "test": ("GET", "metadata-catalog", {"limit": "5"}),
    },
    "freshsales": {
        "label": "Freshsales", "cred": "json",
        "cred_keys": ("portal", "api_key"),
        "format": '{"portal": "your-tenant.myfreshworks.com", "api_key": "..."}  (Authorization: Token token=<api_key>)',
        "secret": "freshsales_creds", "prefix": "api",
        "test": ("GET", "contacts", {"per_page": "1"}),
    },
    "insightly": {
        "label": "Insightly", "cred": "plain", "secret": "insightly_token",
        "format": "API key as plain text (HTTP basic: <key>:)",
        "base": None,   # https://api.<pod>.insightly.com/v3.1
        "test": ("GET", "Contacts", {"top": "1"}),
    },
    "bitrix24": {
        "label": "Битрикс24 (inbound webhook)", "cred": "json",
        "cred_keys": ("webhook_url",),
        "format": '{"webhook_url": "https://yourco.bitrix24.ru/rest/1/xxxxxxxx"}  '
                  '(the vendor inbound webhook; auth travels in the URL)',
        "secret": "bitrix24_creds",
        "test": ("POST", "crm.lead.list", {}),
    },
    "amocrm": {
        "label": "AmoCRM (OAuth, API v4)", "cred": "json",
        "cred_keys": ("subdomain", "access_token"),
        "format": '{"subdomain": "yourco", "access_token": "..."}  '
                  '(Bearer, https://<subdomain>.amocrm.ru/api/v4)',
        "secret": "amocrm_creds",
        "test": ("GET", "leads", {"limit": "1"}),
    },
}

JSON_SECRET_PROVIDERS = tuple(k for k, v in PROVIDERS.items() if v["cred"] == "json")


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
        run_ctx.setdefault("vars", {})["crm"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.crm.refused", {"plugin": "crm-connect"})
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


def _validate_path(path: str) -> str:
    clean = str(path or "").strip().lstrip("/")
    if ".." in clean or "\\" in clean or "%" in clean:
        raise _Refused("path contains forbidden characters (.., backslash, %)")
    if not _PATH_RE.match(clean):
        raise _Refused(f"path has characters outside the allowlist: {clean[:80]!r}")
    return clean


def _validate_object(name: str, what: str = "object") -> str:
    clean = str(name or "").strip()
    if not _NAME_RE.match(clean):
        raise _Refused(f"{what} must be a plain API name (got {clean[:60]!r})")
    return clean


def _validate_pod(pod: str) -> str:
    clean = str(pod or "").strip().lower()
    if not re.match(r"^[a-z0-9]{2,4}$", clean):
        raise _Refused(f"insightly pod must be 2-4 letters/digits (got {clean[:20]!r})")
    return clean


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


# ------------------------------------------------------------------- URLs
def _zoho_domain() -> str:
    return _valid_https_url(_cfg("zoho_api_domain", "https://www.zohoapis.com").strip(),
                            "zoho_api_domain")


def _validate_subdomain(value: str) -> str:
    clean = str(value or "").strip().lower()
    if not re.match(r"^[a-z0-9][a-z0-9-]{1,61}$", clean):
        raise _Refused(f"amocrm subdomain must be letters/digits/dashes "
                       f"(got {clean[:40]!r})")
    return clean


def _insightly_base() -> str:
    pod = _validate_pod(_cfg("insightly_pod", "na1"))
    return f"https://api.{pod}.insightly.com/v3.1"


def _odoo_base(creds: dict) -> str:
    return _valid_https_url(str(creds["url"]).strip(), "odoo url")


def _netsuite_base(account: str) -> str:
    clean = str(account).strip().lower()
    if not _ACCOUNT_RE.match(clean):
        raise _Refused("netsuite account must be letters/digits/dashes (got "
                       f"{clean[:30]!r})")
    return f"https://{clean}.suitetalk.api.netsuite.com/services/rest"


def _freshsales_base(creds: dict) -> str:
    portal = str(creds["portal"]).strip().lower()
    host = portal.split("/")[0]
    if not _HOST_RE.match(host) or "." not in host:
        raise _Refused(f"freshsales portal is not a valid hostname (got {portal[:60]!r})")
    return f"https://{host}/crm/sales"


def _instance_base(creds: dict, what: str) -> str:
    return _valid_https_url(str(creds["instance_url"]).strip(), what)


def _base_url(provider: str, creds) -> str:
    spec = PROVIDERS[provider]
    if provider == "zoho":
        return f"{_zoho_domain()}/{spec['prefix']}"
    if provider == "insightly":
        return _insightly_base()
    if provider == "bitrix24":
        return _valid_https_url(str(creds["webhook_url"]).strip(),
                                "bitrix24 webhook_url")
    if provider == "amocrm":
        sub = _validate_subdomain(creds["subdomain"])
        return f"https://{sub}.amocrm.ru/api/v4"
    if provider == "odoo":
        return _odoo_base(creds)
    if provider == "netsuite":
        return _netsuite_base(creds["account"])
    if provider == "freshsales":
        return f"{_freshsales_base(creds)}/{spec['prefix']}"
    if spec.get("base"):
        return spec["base"]
    return f"{_instance_base(creds, provider + ' instance_url')}/{spec['prefix']}"


# ------------------------------------------------------------------- auth
def _oauth1_params(creds: dict, url: str, method: str, extra_params: dict,
                   nonce: str | None = None, ts: str | None = None) -> dict:
    """RFC 5849 HMAC-SHA256 signing (NetSuite token-based auth)."""
    parsed = urlparse(url)
    base_url = f"{parsed.scheme.lower()}://{(parsed.hostname or '').lower()}" \
               f"{parsed.path or '/'}"
    oauth = {
        "oauth_consumer_key": str(creds["consumer_key"]),
        "oauth_token": str(creds["token_id"]),
        "oauth_signature_method": "HMAC-SHA256",
        "oauth_version": "1.0",
        "oauth_nonce": nonce or _pysecrets.token_hex(12),
        "oauth_timestamp": ts or str(int(time.time())),
    }
    all_params = {**{str(k): str(v) for k, v in (extra_params or {}).items()},
                  **oauth}
    encoded = sorted((quote(k, safe="-._~"), quote(v, safe="-._~"))
                     for k, v in all_params.items())
    param_str = "&".join(f"{k}={v}" for k, v in encoded)
    base = "&".join([method.upper(), quote(base_url, safe="-._~"),
                     quote(param_str, safe="-._~")])
    key = f"{quote(str(creds['consumer_secret']), safe='-._~')}" \
          f"&{quote(str(creds['token_secret']), safe='-._~')}"
    signature = base64.b64encode(
        hmac.new(key.encode(), base.encode(), hashlib.sha256).digest()).decode()
    oauth["oauth_signature"] = signature
    oauth["realm"] = str(creds["account"])
    return oauth


def _auth_headers(provider: str, creds, method: str, url: str,
                  params: dict) -> tuple[dict, dict]:
    """-> (headers, params) with the provider auth merged in."""
    headers = {"Accept": "application/json"}
    if provider == "pipedrive":
        return headers, {**params, "api_token": creds}
    if provider == "insightly":
        token = base64.b64encode(f"{creds}:".encode()).decode()
        return {**headers, "Authorization": f"Basic {token}"}, params
    if provider == "freshsales":
        return {**headers, "Authorization": f"Token token={creds['api_key']}"}, params
    if provider == "zoho":
        return {**headers, "Authorization": f"Zoho-oauthtoken {creds}"}, params
    if provider == "bitrix24":
        return headers, params   # auth travels in the webhook URL itself
    if provider == "amocrm":
        return {**headers,
                "Authorization": f"Bearer {creds['access_token']}"}, params
    if provider == "odoo":
        return headers, params   # creds travel in the JSON-RPC envelope
    if provider == "netsuite":
        oauth = _oauth1_params(creds, url, method, params)
        pairs = ", ".join(f'{k}="{quote(str(v), safe="-._~")}"'
                          for k, v in oauth.items())
        return {**headers, "Authorization": f"OAuth {pairs}"}, params
    # salesforce / hubspot / dynamics / sugar — Bearer
    token = creds if isinstance(creds, str) else str(creds["access_token"])
    return {**headers, "Authorization": f"Bearer {token}"}, params


# ------------------------------------------------------------ HTTP bridge
def _http_request(method: str, url: str, headers: dict | None = None,
                  params: dict | None = None, body: bytes | None = None
                  ) -> tuple[int, str]:
    """THE network door — tests monkeypatch exactly this function."""
    with httpx.Client(timeout=TIMEOUT_S, follow_redirects=False,
                      headers={"User-Agent": USER_AGENT}) as client:
        response = client.request(method, url, headers=headers or {},
                                  params=params or {}, content=body)
    return int(response.status_code), response.text[:RESPONSE_TEXT_CAP]


def _odoo_envelope(creds: dict, service: str, method: str, args: list) -> bytes:
    return json.dumps({
        "jsonrpc": "2.0", "method": "call",
        "params": {"service": service, "method": method,
                   "args": [creds["db"], creds["login"], creds["api_key"]] + list(args)},
    }).encode()


# NOTE: odoo ignores `path` (JSON-RPC is always POST /jsonrpc); netsuite
# signs url+params inside _auth_headers.


def _api_call(provider: str, method: str, path: str, params: dict | None = None,
              data=None, creds=None) -> tuple[bool, int, str]:
    """One HTTP exchange against the provider. -> (ok, status, text)."""
    method = str(method or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = _validate_path(path)
    creds = creds if creds is not None else _creds(provider)
    base = _base_url(provider, creds)
    if provider == "odoo":
        url = f"{base}/jsonrpc"
        call_params = None
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if method != "POST":
            raise _Refused("odoo is JSON-RPC over POST only")
        if isinstance(data, dict) and {"service", "method", "args"} <= set(data):
            body = _odoo_envelope(creds, str(data["service"]),
                                  str(data["method"]), list(data.get("args") or []))
        else:
            raise _Refused("odoo crm_call needs params.data with service/method/args "
                           "(e.g. {'service': 'common', 'method': 'version', 'args': []})")
    else:
        url = f"{base}/{clean_path}" if clean_path else base
        call_params = {str(k): str(v) for k, v in (params or {}).items()}
        headers, call_params = _auth_headers(provider, creds, method, url, call_params)
        body = None
        if data is not None:
            if not isinstance(data, dict):
                raise _Refused("data must be a JSON object (dict)")
            body = json.dumps(data).encode()
            if len(body) > MAX_BODY_BYTES:
                raise _Refused(f"JSON body is {len(body)} bytes — cap is {MAX_BODY_BYTES}")
            headers = {**headers, "Content-Type": "application/json"}
    if provider == "bitrix24" and method != "POST":
        raise _Refused("bitrix24 inbound webhooks are POST-only")
    if provider == "amocrm" and data is not None:
        # AmoCRM v4 create endpoints take a JSON ARRAY of objects
        body = json.dumps([data]).encode()
        if len(body) > MAX_BODY_BYTES:
            raise _Refused(f"JSON body is {len(body)} bytes — cap is {MAX_BODY_BYTES}")
        headers = {**headers, "Content-Type": "application/json"}
    status, text = _http_request(method, url, headers=headers,
                                 params=call_params, body=body)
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
        if parsed.get("id") is not None:
            return str(parsed["id"])[:64]
        embedded = parsed.get("_embedded")
        if isinstance(embedded, dict):
            for value in embedded.values():
                if isinstance(value, list) and value \
                        and isinstance(value[0], dict) \
                        and value[0].get("id") is not None:
                    return str(value[0]["id"])[:64]
        for key in ("data", "result"):
            value = parsed.get(key)
            if isinstance(value, dict) and "id" in value:
                return str(value["id"])[:64]
            if isinstance(value, list) and value and isinstance(value[0], dict) \
                    and "id" in value[0]:
                return str(value[0]["id"])[:64]
            if key == "result" and isinstance(value, (int, str)) \
                    and not isinstance(value, bool):
                return str(value)[:64]   # odoo create returns the bare id
    return ""


def _finish(run_ctx: dict, ok: bool, provider: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    parsed = _parse_json(text)
    _store(run_ctx, {"provider": provider, "what": what, "ok": ok,
                     "status": status, "json": parsed, "text": text[:4096]})
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"crm_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_crm_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {}
    for pid, spec in PROVIDERS.items():
        catalog[pid] = {
            "label": spec["label"],
            "secret": spec["secret"],
            "secret_format": spec["format"],
        }
    _store(run_ctx, {"providers": catalog})
    return True, (f"crm_connect: {len(catalog)} CRM providers available "
                  f"({', '.join(sorted(catalog))}) -> {{crm.providers}}")


def action_crm_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"crm_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    spec = PROVIDERS[provider]
    try:
        method, path, extra = spec["test"]
        if provider == "odoo":
            ok, status, text = _run(provider, "POST", "",
                                    data={"service": "common", "method": "version",
                                          "args": []})
        else:
            ok, status, text = _run(provider, method, path, params=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"crm_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"crm_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, "test")
    return ok_detail, detail


def action_crm_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"crm_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    method = str(params.get("method") or "GET")
    path = str(params.get("path") or "")
    call_params = params.get("params") if isinstance(params.get("params"), dict) else None
    data = params.get("data") if isinstance(params.get("data"), dict) else None
    try:
        ok, status, text = _run(provider, method, path, params=call_params, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"crm_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"crm_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"{method} {path[:60]}")
    return ok_detail, detail


def action_crm_create_record(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"crm_connect: unknown provider {provider[:40]!r}"
    data = params.get("data")
    if not isinstance(data, dict) or not data:
        return False, "crm_connect: 'data' must be a non-empty JSON object"
    default_object = {
        "salesforce": "Contact", "hubspot": "contacts", "dynamics": "contacts",
        "zoho": "Contacts", "odoo": "crm.lead", "pipedrive": "deals",
        "sugar": "Accounts", "netsuite": "customer", "freshsales": "contacts",
        "insightly": "Contacts", "bitrix24": "lead", "amocrm": "leads",
    }[provider]
    obj = _validate_object(params.get("object") or default_object, "object")
    try:
        if provider == "odoo":
            ok, status, text = _run(provider, "POST", "",
                                    data={"service": "object", "method": "execute_kw",
                                          "args": [obj, "create", [data]]})
        elif provider == "hubspot":
            ok, status, text = _run(provider, "POST", f"crm/v3/objects/{obj}",
                                    data={"properties": data})
        elif provider == "zoho":
            ok, status, text = _run(provider, "POST", obj, data={"data": [data]})
        elif provider == "freshsales":
            ok, status, text = _run(provider, "POST", obj, data=data)
        elif provider == "insightly":
            ok, status, text = _run(provider, "POST", obj, data=data)
        elif provider == "bitrix24":
            ok, status, text = _run(provider, "POST", f"crm.{obj}.add",
                                    data={"fields": data})
        elif provider == "amocrm":
            ok, status, text = _run(provider, "POST", obj, data=data)
        else:   # salesforce / dynamics / pipedrive / sugar / netsuite
            ok, status, text = _run(provider, "POST", obj, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"crm_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"crm_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"create {obj}")
    parsed = _parse_json(text)
    new_id = _extract_id(parsed) if ok_detail else ""
    if new_id:
        try:
            run_ctx.setdefault("vars", {}).setdefault("crm", {})["record_id"] = new_id
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — new record id {new_id}"
    return ok_detail, detail


def action_crm_search(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"crm_connect: unknown provider {provider[:40]!r}"
    query = str(params.get("query") or "").strip()
    if not query:
        return False, "crm_connect: 'query' is required"
    limit = max(1, min(_int_or(params.get("limit"), 10), 50))
    default_object = {
        "salesforce": "", "hubspot": "contacts", "dynamics": "contacts",
        "zoho": "Contacts", "odoo": "crm.lead", "pipedrive": "",
        "sugar": "Accounts", "netsuite": "customer", "freshsales": "",
        "insightly": "", "bitrix24": "lead", "amocrm": "leads",
    }[provider]
    obj = str(params.get("object") or default_object).strip()
    try:
        if provider == "salesforce":
            ok, status, text = _run(provider, "GET", "query", params={"q": query})
        elif provider == "hubspot":
            _validate_object(obj, "object")
            ok, status, text = _run(provider, "POST", f"crm/v3/objects/{obj}/search",
                                    data={"query": query, "limit": limit})
        elif provider == "dynamics":
            entity_set = _validate_object(obj or "contacts", "entity set")
            odata_filter = str(params.get("filter") or "").strip() \
                or "contains(name,'" + query.replace("'", "''") + "')"
            ok, status, text = _run(provider, "GET", entity_set,
                                    params={"$filter": odata_filter, "$top": str(limit)})
        elif provider == "zoho":
            _validate_object(obj or "Contacts", "object")
            ok, status, text = _run(provider, "GET", f"{obj}/search",
                                    params={"q": query, "per_page": str(limit)})
        elif provider == "odoo":
            model = _validate_object(obj or "crm.lead", "model")
            fields = params.get("fields") if isinstance(params.get("fields"), list) \
                else ["id", "name"]
            ok, status, text = _run(
                provider, "POST", "",
                data={"service": "object", "method": "execute_kw",
                      "args": [model, "search_read",
                               [[["name", "ilike", query]]],
                               {"fields": fields[:12], "limit": limit}]})
        elif provider == "pipedrive":
            ok, status, text = _run(provider, "GET", "item/search",
                                    params={"q": query[:200], "exact": "false",
                                            "limit": str(limit)})
        elif provider == "sugar":
            module = _validate_object(obj or "Accounts", "module")
            ok, status, text = _run(provider, "GET", f"{module}/filter",
                                    params={"q": query, "max_num": str(limit)})
        elif provider == "netsuite":
            record_type = _validate_object(obj or "customer", "record type")
            ok, status, text = _run(provider, "GET", record_type,
                                    params={"q": query[:200], "limit": str(limit)})
        elif provider == "freshsales":
            ok, status, text = _run(provider, "GET", "search",
                                    params={"q": query[:200]})
        elif provider == "bitrix24":
            module = _validate_object(obj or "lead", "object")
            ok, status, text = _run(provider, "POST", f"crm.{module}.list",
                                    data={"filter": {"TITLE": query[:200]},
                                          "limit": limit})
        elif provider == "amocrm":
            entity = _validate_object(obj or "leads", "entity")
            ok, status, text = _run(provider, "GET", entity,
                                    params={"query": query[:200],
                                            "limit": str(limit)})
        else:   # insightly
            ok, status, text = _run(provider, "GET", "Search",
                                    params={"q": query[:200]})
    except _Refused as refused:
        _emit_refused()
        return False, f"crm_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"crm_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"search {obj or provider}")
    if ok_detail:
        parsed = _parse_json(text)
        count = 0
        if isinstance(parsed, dict):
            for key in ("records", "data", "results", "value", "items"):
                if isinstance(parsed.get(key), list):
                    count = len(parsed[key])
                    break
            if not count:
                embedded = parsed.get("_embedded")
                if isinstance(embedded, dict):
                    for value in embedded.values():
                        if isinstance(value, list):
                            count = max(count, len(value))
            if not count and isinstance(parsed.get("result"), list):
                count = len(parsed["result"])
        elif isinstance(parsed, list):
            count = len(parsed)
        return True, f"crm_connect: {provider} search '{query[:60]}' — " \
                      f"HTTP {status}, ~{count} hit(s) -> {{crm.result}}"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "crm-connect ready — 12 CRMs behind one REST bridge; "
            "set per-provider secrets on the Plugins page (see crm_providers)")


def on_unload(ctx) -> None:
    ctx.log("info", "crm-connect unloaded")
