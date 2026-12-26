# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — cn-work-connect: China's corporate suites behind one bridge.

The integrations wave, China-work edition. ONE plugin owns the category:

    WeCom (WeChat Work)  corpid + corpsecret -> gettoken (cached),
                         then message/send on qyapi.weixin.qq.com
    DingTalk             appkey + appsecret -> gettoken (cached), then
                         the asyncsend_v2 work-notification robot on
                         oapi.dingtalk.com
    Feishu / Lark        app_id + app_secret -> tenant_access_token
                         (cached), then im/v1/messages on open.feishu.cn

Actions (all return (ok, detail), never raise):
    cn_providers   the catalog + the exact secret format per suite
    cn_test        cheap authenticated ping (the token fetch itself)
    cn_call        generic bridge to any documented endpoint
    cn_send_message pre-mapped text-message send per suite; the
                    platform response id lands in vars["cnwork"]["message_id"]

Security posture:
  - https ONLY on the fixed vendor hosts;
  - secrets never leave the Fernet store except into the token request /
    auth header and never appear in details, logs or events;
  - access tokens are cached in-process only (never persisted, never
    logged) and expire 60 s early, keyed by a secret-free fingerprint;
  - paths are whitelisted (charset regex, no ".."), methods whitelisted,
    outbound bodies and inbound answers are capped;
  - every refusal (unknown suite, missing or malformed credentials, bad
    path) is audited as custom.cnwork.refused.
"""
import base64
import hashlib
import json
import re
import threading
import time
from urllib.parse import quote, urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-cn-work-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
MAX_BODY_BYTES = 64 * 1024
DETAIL_TEXT_CAP = 160
TOKEN_EARLY_EXPIRY_S = 60

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
_PATH_RE = re.compile(r"^[A-Za-z0-9_./:$-]{0,300}$")

PROVIDERS = {
    "wecom": {
        "label": "WeCom (WeChat Work)",
        "secret": "wecom_creds",
        "cred_keys": ("corp_id", "corp_secret", "agent_id"),
        "format": '{"corp_id": "ww...", "corp_secret": "...", '
                  '"agent_id": "1000002"}  (self-built app credentials)',
    },
    "dingtalk": {
        "label": "DingTalk",
        "secret": "dingtalk_creds",
        "cred_keys": ("app_key", "app_secret", "agent_id"),
        "format": '{"app_key": "ding...", "app_secret": "...", '
                  '"agent_id": "123456"}  (work-notification robot)',
    },
    "feishu": {
        "label": "Feishu / Lark",
        "secret": "feishu_creds",
        "cred_keys": ("app_id", "app_secret"),
        "format": '{"app_id": "cli_...", "app_secret": "..."}  '
                  '(tenant app, im:permission scope)',
    },
}

# token cache: (suite, fingerprint) -> (token, expires_at epoch)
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


def _store(run_ctx: dict, payload: dict) -> None:
    try:
        run_ctx.setdefault("vars", {})["cnwork"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.cnwork.refused", {"plugin": "cn-work-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _validate_path(path: str) -> str:
    clean = str(path or "").strip().lstrip("/")
    if ".." in clean or "\\" in clean or "%" in clean:
        raise _Refused("path contains forbidden characters (.., backslash, %)")
    if not _PATH_RE.match(clean):
        raise _Refused(f"path has characters outside the allowlist: {clean[:80]!r}")
    return clean


def _fingerprint(creds: dict) -> str:
    material = json.dumps(creds, sort_keys=True)
    return hashlib.sha256(material.encode()).hexdigest()[:16]


# ------------------------------------------------------------- credentials
def _secret_raw(secret_name: str) -> str:
    try:
        raw = CTX.secret(secret_name) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    return raw.strip()


def _creds(provider: str):
    """-> JSON creds (dict); raises _Refused."""
    spec = PROVIDERS[provider]
    raw = _secret_raw(spec["secret"])
    if not raw:
        raise _Refused(f"secret '{spec['secret']}' is empty — set it on the Plugins page")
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


# ------------------------------------------------------------ token glue
def _token_url(provider: str, creds: dict) -> tuple[str, str]:
    """-> (url, request_body_or_none) for the token endpoint."""
    if provider == "wecom":
        return (f"https://qyapi.weixin.qq.com/cgi-bin/gettoken"
                f"?corpid={quote(str(creds['corp_id']), safe='')}"
                f"&corpsecret={quote(str(creds['corp_secret']), safe='')}"), ""
    if provider == "dingtalk":
        return ("https://oapi.dingtalk.com/gettoken"
                f"?appkey={quote(str(creds['app_key']), safe='')}"
                f"&appsecret={quote(str(creds['app_secret']), safe='')}"), ""
    return ("https://open.feishu.cn/open-apis/auth/v3/"
            "tenant_access_token/internal",
            json.dumps({"app_id": creds["app_id"],
                        "app_secret": creds["app_secret"]}))


def _fetch_token(provider: str, creds: dict) -> str:
    key = (provider, _fingerprint(creds))
    now = time.time()
    with _TOKENS_LOCK:
        cached = _TOKENS.get(key)
        if cached and cached[1] > now:
            return cached[0]
    url, body = _token_url(provider, creds)
    headers = {"Accept": "application/json"}
    if body:
        headers["Content-Type"] = "application/json"
    status, text = _http_request("POST" if body else "GET", url,
                                 headers=headers,
                                 body=(body.encode() if body else None))
    parsed = _parse_json(text)
    token = ""
    ttl = 0
    if isinstance(parsed, dict):
        if provider == "wecom":
            token = str(parsed.get("access_token") or "")
            ttl = _int_or(parsed.get("expires_in"), 0)
            if str(parsed.get("errcode") or "0") not in ("0", ""):
                token = ""
        elif provider == "dingtalk":
            token = str(parsed.get("access_token") or parsed.get("accessToken") or "")
            ttl = _int_or(parsed.get("expires_in"), 0)
            if str(parsed.get("errcode") or "0") not in ("0", ""):
                token = ""
        else:
            token = str(parsed.get("tenant_access_token") or "")
            ttl = _int_or(parsed.get("expire"), 0)
            if _int_or(parsed.get("code"), -1) != 0:
                token = ""
    if status < 200 or status >= 300 or not token:
        raise _Refused(f"{provider} token request failed (HTTP {status}) — "
                       "check the suite credentials")
    with _TOKENS_LOCK:
        _TOKENS[key] = (token, now + max(ttl - TOKEN_EARLY_EXPIRY_S, 30))
    return token


def _token_param(provider: str, token: str) -> str:
    if provider == "feishu":
        return ""   # feishu uses the Authorization header
    return f"?access_token={quote(token, safe='')}"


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


def _api_call(provider: str, method: str, path: str, params: dict | None = None,
              data=None, creds=None) -> tuple[bool, int, str]:
    """One HTTP exchange against the suite. -> (ok, status, text)."""
    method = str(method or "GET").upper()
    if method not in ALLOWED_METHODS:
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = _validate_path(path)
    creds = creds if creds is not None else _creds(provider)
    token = _fetch_token(provider, creds)
    if provider == "wecom":
        url = f"https://qyapi.weixin.qq.com/cgi-bin/{clean_path}" \
              f"{_token_param(provider, token)}"
    elif provider == "dingtalk":
        url = f"https://oapi.dingtalk.com/{clean_path}" \
              f"{_token_param(provider, token)}"
    else:
        url = f"https://open.feishu.cn/{clean_path}"
    call_params = {str(k): str(v) for k, v in (params or {}).items()}
    headers = {"Accept": "application/json"}
    if provider == "feishu":
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if data is not None:
        if not isinstance(data, dict):
            raise _Refused("data must be a JSON object (dict)")
        body = json.dumps(data).encode()
        if len(body) > MAX_BODY_BYTES:
            raise _Refused(f"JSON body is {len(body)} bytes — cap is {MAX_BODY_BYTES}")
        headers = {**headers, "Content-Type": "application/json"}
    status, text = _http_request(method, url, headers=headers,
                                 params=call_params, body=body)
    return 200 <= status < 300, status, text


def _run(provider: str, method: str, path: str, params=None, data=None
         ) -> tuple[bool, int, str]:
    return _api_call(provider, method, path, params=params, data=data)


# ------------------------------------------------------- platform verdicts
def _platform_ok(provider: str, parsed) -> tuple[bool, str]:
    """Vendor envelopes carry their own status codes — check them."""
    if not isinstance(parsed, dict):
        return True, ""
    if provider == "feishu":
        code = _int_or(parsed.get("code"), -1)
        if code != 0:
            return False, f"feishu code {code}: {str(parsed.get('msg'))[:80]}"
        return True, ""
    errcode = _int_or(parsed.get("errcode"), -1)
    if errcode != 0:
        return False, f"errcode {errcode}: {str(parsed.get('errmsg'))[:80]}"
    return True, ""


# ----------------------------------------------------------------- output
def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _extract_message_id(provider: str, parsed) -> str:
    if not isinstance(parsed, dict):
        return ""
    for key in ("msgid", "message_id", "task_id", "taskId"):
        if parsed.get(key) is not None:
            return str(parsed[key])[:64]
    data = parsed.get("data")
    if isinstance(data, dict):
        for key in ("message_id", "task_id"):
            if data.get(key) is not None:
                return str(data[key])[:64]
    return ""


def _finish(run_ctx: dict, ok: bool, provider: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    parsed = _parse_json(text)
    _store(run_ctx, {"provider": provider, "what": what, "ok": ok,
                     "status": status, "json": parsed, "text": text[:4096]})
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"cn_work_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_cn_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {}
    for pid, spec in PROVIDERS.items():
        catalog[pid] = {
            "label": spec["label"],
            "secret": spec["secret"],
            "secret_format": spec["format"],
        }
    _store(run_ctx, {"providers": catalog})
    return True, (f"cn_work_connect: {len(catalog)} suites available "
                  f"({', '.join(sorted(catalog))}) -> {{cnwork.providers}}")


def action_cn_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"cn_work_connect: unknown suite {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        creds = _creds(provider)
        token = _fetch_token(provider, creds)
        ok, status, text = True, 200, json.dumps({"ok": True, "token_seen": bool(token)})
    except _Refused as refused:
        _emit_refused()
        return False, f"cn_work_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"cn_work_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text, "test")
    return ok_detail, detail


def action_cn_call(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"cn_work_connect: unknown suite {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    method = str(params.get("method") or "GET")
    path = str(params.get("path") or "")
    if not path:
        return False, "cn_work_connect: 'path' is required (e.g. cgi-bin/user/list)"
    call_params = params.get("params") if isinstance(params.get("params"), dict) else None
    data = params.get("data") if isinstance(params.get("data"), dict) else None
    try:
        ok, status, text = _run(provider, method, path, params=call_params, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"cn_work_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"cn_work_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    parsed = _parse_json(text)
    vendor_ok, vendor_reason = _platform_ok(provider, parsed)
    ok_detail, detail = _finish(run_ctx, vendor_ok, provider, status, text,
                                f"{method} {path[:60]}")
    if not vendor_ok and ok_detail is False:
        detail = f"cn_work_connect: {detail}" if not detail.startswith("cn_work_connect") else detail
        return False, detail
    return ok_detail, detail


def action_cn_send_message(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"cn_work_connect: unknown suite {provider[:40]!r}"
    text = str(params.get("text") or "").strip()
    if not text:
        return False, "cn_work_connect: 'text' is required"
    text = text[:4000]
    try:
        creds = _creds(provider)
        if provider == "wecom":
            agent_id = _int_or(creds.get("agent_id"), 0)
            if not agent_id:
                raise _Refused("wecom creds miss a numeric agent_id")
            data = {
                "touser": str(params.get("touser") or "")[:400] or None,
                "toparty": str(params.get("toparty") or "")[:400] or None,
                "totag": str(params.get("totag") or "")[:400] or None,
                "msgtype": "text",
                "agentid": agent_id,
                "text": {"content": text},
            }
            data = {k: v for k, v in data.items() if v}
            if not any(data.get(k) for k in ("touser", "toparty", "totag")):
                raise _Refused("wecom send needs touser / toparty / totag")
            ok, status, text_out = _run(provider, "POST", "message/send",
                                        data=data)
        elif provider == "dingtalk":
            agent_id = _int_or(creds.get("agent_id"), 0)
            if not agent_id:
                raise _Refused("dingtalk creds miss a numeric agent_id")
            userid = str(params.get("userid") or "").strip()[:80]
            if not userid:
                raise _Refused("dingtalk send needs params.userid "
                               "(asyncsend_v2 targets one user)")
            data = {
                "agent_id": agent_id,
                "userid_list": userid,
                "msg": {"msgtype": "text", "text": {"content": text}},
            }
            ok, status, text_out = _run(
                provider, "POST",
                "topapi/message/corpconversation/asyncsend_v2", data=data)
        else:   # feishu
            receive_id = str(params.get("receive_id") or "").strip()[:80]
            receive_type = str(params.get("receive_id_type") or "open_id").strip()
            if receive_type not in ("open_id", "user_id", "union_id",
                                    "email", "chat_id"):
                raise _Refused("feishu receive_id_type must be open_id / "
                               "user_id / union_id / email / chat_id")
            if not receive_id:
                raise _Refused("feishu send needs params.receive_id")
            data = {
                "receive_id": receive_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            }
            ok, status, text_out = _run(
                provider, "POST", "open-apis/im/v1/messages",
                params={"receive_id_type": receive_type}, data=data)
    except _Refused as refused:
        _emit_refused()
        return False, f"cn_work_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"cn_work_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    parsed = _parse_json(text_out)
    vendor_ok, vendor_reason = _platform_ok(provider, parsed)
    ok_detail, detail = _finish(run_ctx, vendor_ok, provider, status, text_out,
                                "send message")
    message_id = _extract_message_id(provider, parsed) if vendor_ok else ""
    if message_id:
        try:
            run_ctx.setdefault("vars", {}).setdefault("cnwork", {})["message_id"] = message_id
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — message id {message_id}"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "cn-work-connect ready — WeCom / DingTalk / Feishu "
            "behind one bridge; set per-suite secrets on the Plugins page "
            "(see cn_providers)")


def on_unload(ctx) -> None:
    ctx.log("info", "cn-work-connect unloaded")
