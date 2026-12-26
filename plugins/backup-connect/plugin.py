# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — backup-connect: S3-compatible backup targets.

Providers (adapter rows, one SIGNATURE for all — AWS Signature v4,
implemented with the standard library only, no vendor SDK):

    Amazon S3        https://s3.amazonaws.com (path-style), region config
    Backblaze B2     S3-compatible endpoint (s3.<region>.backblazeb2.com)
    Wasabi           S3-compatible endpoint (s3.wasabisys.com)
    custom           ANY https S3-compatible endpoint (MinIO, Cloudflare
                     R2, storage gateways) — admin-provisioned URL,
                     https-validated like the CRM instance URLs

Actions (all return (ok, detail), never raise):
    bk_targets    catalog + the exact secret pair each target expects
    bk_test       cheap authenticated HEAD of one bucket
    bk_put        upload one text/JSON snapshot (outbound cap,
                  config-clamped; the object key is auto-dated unless
                  params.key is given)
    bk_list       list the last backup objects under a prefix
                  (list-type=2, entity-hardened XML parsing)
    bk_get        download one object as text (20 KB answer cap)

Deliberately NO delete action — a backup bridge must not be able to
destroy backups. Every refusal (unknown target, missing credentials,
non-https endpoint, bad bucket/key, oversized payload) is audited as
custom.backup.refused. The network door is ONE function (_http_request)
so tests run offline against canned answers — including the published
AWS Signature v4 test vector from the AWS General Reference.
"""
import datetime as _dt
import hashlib
import hmac
import json
import re
import xml.etree.ElementTree as _ET
from urllib.parse import quote, urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-backup-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
DETAIL_TEXT_CAP = 160
MAX_KEYS = 100
DEFAULT_PAYLOAD_KB = 100
MAX_PAYLOAD_KB_CAP = 1024

_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_KEY_RE = re.compile(r"^[A-Za-z0-9/._-]{1,300}$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
_REGION_RE = re.compile(r"^[a-z0-9-]{1,32}$")
_XML_ENTITY_RE = re.compile(r"<!\s*ENTITY", re.IGNORECASE)

PROVIDERS = {
    "aws": {
        "label": "Amazon S3",
        "access": "aws_access_key",
        "secret": "aws_secret_key",
        "endpoint_key": "",                       # fixed endpoint
        "endpoint_default": "https://s3.amazonaws.com",
        "region_key": "region_aws",
        "region_default": "us-east-1",
        "format": "AWS IAM access key id + secret access key "
                  "(two plain-text secrets)",
    },
    "backblaze": {
        "label": "Backblaze B2 (S3 endpoint)",
        "access": "backblaze_key_id",
        "secret": "backblaze_app_key",
        "endpoint_key": "endpoint_backblaze",
        "endpoint_default": "https://s3.us-west-004.backblazeb2.com",
        "region_key": "region_backblaze",
        "region_default": "us-west-004",
        "format": "B2 application keyId + applicationKey "
                  "(two plain-text secrets)",
    },
    "wasabi": {
        "label": "Wasabi (S3 endpoint)",
        "access": "wasabi_access_key",
        "secret": "wasabi_secret_key",
        "endpoint_key": "endpoint_wasabi",
        "endpoint_default": "https://s3.wasabisys.com",
        "region_key": "region_wasabi",
        "region_default": "us-east-1",
        "format": "Wasabi access key + secret key (two plain-text secrets)",
    },
    "custom": {
        "label": "Custom S3-compatible endpoint (MinIO, R2, gateway)",
        "access": "custom_access_key",
        "secret": "custom_secret_key",
        "endpoint_key": "endpoint_custom",
        "endpoint_default": "",
        "region_key": "region_custom",
        "region_default": "us-east-1",
        "format": "Any S3-compatible access key + secret key "
                  "(two plain-text secrets)",
    },
}


class _Refused(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# ------------------------------------------------------------------ helpers
def _cfg(key: str, default: str) -> str:
    if CTX is None:
        return default
    try:
        return str(CTX.config(key) or default)
    except Exception:  # noqa: BLE001 — unset config falls back
        return default


def _store(run_ctx: dict, payload: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["backup"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.backup.refused", {"plugin": "backup-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _secret_text(name: str) -> str:
    try:
        raw = CTX.secret(name) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    raw = raw.strip()
    if not raw:
        raise _Refused(f"secret '{name}' is empty — set it on the Plugins page")
    return raw


def _payload_cap() -> int:
    kb = _int_or(_cfg("max_payload_kb", str(DEFAULT_PAYLOAD_KB)),
                 DEFAULT_PAYLOAD_KB)
    return max(1, min(kb, MAX_PAYLOAD_KB_CAP)) * 1024


def _int_or(value, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _endpoint(target: str) -> str:
    spec = PROVIDERS[target]
    url = (_cfg(spec["endpoint_key"], spec["endpoint_default"])
           if spec["endpoint_key"] else spec["endpoint_default"]).strip()
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https":
        raise _Refused(f"{target} endpoint must start with https:// "
                       f"(got {url[:60]!r})")
    host = (parsed.hostname or "").lower()
    if not _HOST_RE.match(host):
        raise _Refused(f"{target} endpoint host is not a valid hostname "
                       f"(got {host[:60]!r})")
    if parsed.username or parsed.password:
        raise _Refused("endpoint must not embed credentials in the URL")
    if parsed.path.rstrip("/"):
        raise _Refused("endpoint must be the bare service root "
                       "(no path, no bucket)")
    return url.rstrip("/")


def _region(target: str) -> str:
    spec = PROVIDERS[target]
    region = _cfg(spec["region_key"], spec["region_default"]).strip().lower()
    if not _REGION_RE.match(region):
        raise _Refused(f"{target} region has forbidden characters: "
                       f"{region[:40]!r}")
    return region


def _creds(target: str) -> tuple[str, str]:
    spec = PROVIDERS[target]
    return (_secret_text(spec["access"]), _secret_text(spec["secret"]))


def _bucket(params: dict) -> str:
    bucket = str(params.get("bucket") or "").strip()
    if not _BUCKET_RE.match(bucket):
        raise _Refused("bucket must be a lowercase S3 bucket name "
                       f"(got {bucket[:60]!r})")
    return bucket


def _object_key(params: dict, required: bool) -> str:
    key = str(params.get("key") or "").strip()
    if not key and not required:
        now = _dt.datetime.now(_dt.timezone.utc)
        name = str(params.get("name") or "snapshot").strip() or "snapshot"
        name = re.sub(r"[^A-Za-z0-9_-]", "-", name)[:60]
        key = (f"backups/{now:%Y-%m-%d}/{name}-{now:%H%M%S}.json")
    if not key:
        raise _Refused("'key' is required for bk_get")
    if ".." in key:
        raise _Refused("key contains '..' (path traversal is refused)")
    if not _KEY_RE.match(key):
        raise _Refused("key has characters outside the allowlist "
                       f"(got {key[:60]!r})")
    return key.lstrip("/")


# ------------------------------------------------------- AWS SigV4 (stdlib)
def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _uri_encode(value: str, encode_slash: bool = True) -> str:
    safe = "-._~" + ("" if encode_slash else "/")
    return quote(value, safe=safe)


def _canonical_query(params: dict) -> str:
    pairs = sorted((_uri_encode(str(k)), _uri_encode(str(v)))
                   for k, v in (params or {}).items())
    return "&".join(f"{k}={v}" for k, v in pairs)


def _sigv4_signing_key(secret_key: str, datestamp: str, region: str,
                       service: str) -> bytes:
    k_date = _hmac_sha256(f"AWS4{secret_key}".encode(), datestamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _sigv4_authorization(method: str, host: str, uri: str, query: str,
                         payload_hash: str, access_key: str,
                         secret_key: str, region: str, service: str,
                         amz_date: str,
                         signed_header_values: dict | None = None
                         ) -> str:
    """AWS Signature v4, headers variant. `amz_date` = YYYYMMDD'T'HHMMSS'Z'.

    `signed_header_values` carries OPTIONAL extra signed headers (the
    S3 door passes x-amz-content-sha256; the published AWS General
    Reference vector passes none — host + x-amz-date only). Pure
    function (no clock, no network) — pinned by the offline suite.
    """
    values = dict(signed_header_values or {})
    headers = {"host": host, "x-amz-date": amz_date, **values}
    names = sorted(headers)
    canonical_headers = "".join(f"{n}:{headers[n]}\n" for n in names)
    signed_headers = ";".join(names)
    canonical_request = "\n".join([
        method.upper(), uri, query, canonical_headers, signed_headers,
        payload_hash])
    datestamp = amz_date[:8]
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256", amz_date,
        f"{datestamp}/{region}/{service}/aws4_request",
        _sha256_hex(canonical_request.encode())])
    signature = hmac.new(
        _sigv4_signing_key(secret_key, datestamp, region, service),
        string_to_sign.encode(), hashlib.sha256).hexdigest()
    scope = f"{datestamp}/{region}/{service}/aws4_request"
    return (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}")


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


def _s3_call(target: str, method: str, bucket: str, key: str = "",
             query: dict | None = None, body: bytes | None = None,
             content_type: str | None = None) -> tuple[bool, int, str]:
    method = str(method or "GET").upper()
    if method not in ("GET", "HEAD", "PUT"):
        raise _Refused(f"method {method!r} is not allowed")
    endpoint = _endpoint(target)
    host = (urlparse(endpoint).hostname or "").lower()
    uri = f"/{bucket}" + (f"/{key}" if key else "")
    canonical_uri = "/".join(_uri_encode(seg, encode_slash=False)
                             for seg in uri.split("/"))
    payload_hash = _sha256_hex(body or b"")
    access_key, secret_key = _creds(target)
    now = _dt.datetime.now(_dt.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    auth = _sigv4_authorization(method, host, canonical_uri,
                                _canonical_query(query), payload_hash,
                                access_key, secret_key, _region(target),
                                "s3", amz_date,
                                {"x-amz-content-sha256": payload_hash})
    headers = {"Authorization": auth,
               "x-amz-content-sha256": payload_hash,
               "x-amz-date": amz_date}
    if content_type:
        headers["Content-Type"] = content_type
    url = f"{endpoint}{uri}"
    status, text = _http_request(method, url, headers=headers,
                                 params=query or {}, body=body)
    return 200 <= status < 300, status, text


def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _finish(run_ctx: dict, ok: bool, target: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"backup_connect: {target} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_bk_targets(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {tid: {"label": spec["label"],
                     "secrets": [spec["access"], spec["secret"]],
                     "secret_format": spec["format"]}
               for tid, spec in PROVIDERS.items()}
    _store(run_ctx, {"targets": catalog})
    return True, (f"backup_connect: {len(catalog)} targets available "
                  f"({', '.join(sorted(catalog))}) -> {{backup.targets}}")


def action_bk_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    target = str(params.get("target") or "").strip().lower()
    if target not in PROVIDERS:
        _emit_refused()
        return False, f"backup_connect: unknown target {target[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        bucket = _bucket(params)
        ok, status, text = _s3_call(target, "HEAD", bucket)
    except _Refused as refused:
        _emit_refused()
        return False, f"backup_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"backup_connect: {target} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, target, status, text, f"HEAD {bucket}")


def action_bk_put(params: dict, run_ctx: dict) -> tuple[bool, str]:
    target = str(params.get("target") or "").strip().lower()
    if target not in PROVIDERS:
        _emit_refused()
        return False, f"backup_connect: unknown target {target[:40]!r}"
    data = params.get("data")
    if isinstance(data, dict):
        payload = json.dumps(data, ensure_ascii=False,
                             sort_keys=True).encode()
        content_type = "application/json"
    elif isinstance(data, str):
        payload = data.encode()
        content_type = str(params.get("content_type") or "text/plain")
    else:
        _emit_refused()
        return False, ("backup_connect: 'data' must be a JSON object or a "
                       "string — backups are text/JSON (files-io or "
                       "storage-connect cover binaries)")
    cap = _payload_cap()
    if len(payload) > cap:
        _emit_refused()
        return False, (f"backup_connect: payload {len(payload)} bytes "
                       f"exceeds the {cap // 1024} KB cap "
                       "(max_payload_kb config)")
    try:
        bucket = _bucket(params)
        key = _object_key(params, required=False)
        ok, status, text = _s3_call(target, "PUT", bucket, key,
                                    body=payload,
                                    content_type=content_type)
    except _Refused as refused:
        _emit_refused()
        return False, f"backup_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"backup_connect: {target} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, target, status, text,
                                f"PUT {key} ({len(payload)} B)")
    if ok:
        _store(run_ctx, {"target": target, "bucket": bucket, "key": key,
                         "bytes": len(payload), "ok": True,
                         "status": status})
        return True, (f"backup_connect: uploaded {bucket}/{key} "
                      f"({len(payload)} B) -> {{backup.key}}")
    return ok_detail, detail


def _parse_listing(text: str) -> list[dict]:
    if _XML_ENTITY_RE.search(text or ""):
        raise _Refused("listing contains an XML ENTITY declaration — refused")
    try:
        root = _ET.fromstring(text)
    except _ET.ParseError:
        raise _Refused("listing is not parseable XML")
    objects = []
    for contents in root.iter("Contents"):
        objects.append({
            "key": (contents.findtext("Key") or "")[:300],
            "size": (contents.findtext("Size") or "")[:20],
            "last_modified": (contents.findtext("LastModified") or "")[:32],
        })
    return objects


def action_bk_list(params: dict, run_ctx: dict) -> tuple[bool, str]:
    target = str(params.get("target") or "").strip().lower()
    if target not in PROVIDERS:
        _emit_refused()
        return False, f"backup_connect: unknown target {target[:40]!r}"
    max_keys = max(1, min(_int_or(params.get("max_keys"), 20), MAX_KEYS))
    prefix = str(params.get("prefix") or "backups/").strip() or "backups/"
    if not _KEY_RE.match(prefix):
        _emit_refused()
        return False, "backup_connect: prefix has forbidden characters"
    try:
        bucket = _bucket(params)
        ok, status, text = _s3_call(target, "GET", bucket,
                                    query={"list-type": "2",
                                           "prefix": prefix,
                                           "max-keys": str(max_keys)})
    except _Refused as refused:
        _emit_refused()
        return False, f"backup_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"backup_connect: {target} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    if ok:
        try:
            objects = _parse_listing(text)
        except _Refused as refused:
            _emit_refused()
            return False, f"backup_connect: refused — {refused.reason}"
        _store(run_ctx, {"target": target, "bucket": bucket,
                         "prefix": prefix, "objects": objects})
        names = [o["key"] for o in objects[:5]]
        return True, (f"backup_connect: {len(objects)} object(s) under "
                      f"{bucket}/{prefix}: {', '.join(names)[:120]}"
                      f" -> {{backup.objects}}")
    return _finish(run_ctx, ok, target, status, text, f"LIST {prefix}")


def action_bk_get(params: dict, run_ctx: dict) -> tuple[bool, str]:
    target = str(params.get("target") or "").strip().lower()
    if target not in PROVIDERS:
        _emit_refused()
        return False, f"backup_connect: unknown target {target[:40]!r}"
    try:
        bucket = _bucket(params)
        key = _object_key(params, required=True)
        ok, status, text = _s3_call(target, "GET", bucket, key)
    except _Refused as refused:
        _emit_refused()
        return False, f"backup_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"backup_connect: {target} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, target, status, text,
                                f"GET {key}")
    if ok:
        parsed = _parse_json(text)
        _store(run_ctx, {"target": target, "bucket": bucket, "key": key,
                         "ok": True, "status": status,
                         "json": parsed, "text": text[:4096]})
        return True, (f"backup_connect: {bucket}/{key} — {len(text)} chars "
                      f"-> {{backup.text}} / {{backup.json}}")
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "backup-connect ready — S3-compatible targets (AWS, "
            "Backblaze B2, Wasabi, custom); set the secret pair of every "
            "target you plan to use")


def on_unload(ctx) -> None:
    ctx.log("info", "backup-connect unloaded")
