# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — chat-connect: Microsoft Teams + Gmail behind one bridge.

Slack is intentionally NOT here: the pack's slack-adapter owns the Slack
transport and posting (kernel contract message.send / hitl.request /
chat.read). This plugin covers the providers slack-adapter does not.

Providers (adapter rows):

    Teams   Microsoft Graph — POST /v1.0/teams/{team}/channels/{channel}/
            messages (Access token with ChannelMessage.Send)
    Gmail   gmail.googleapis.com — messages.send with a plain-text MIME
            envelope (scope gmail.send)

Actions (all return (ok, detail), never raise):
    chat_providers    catalog + exact secret formats
    chat_test         cheap authenticated ping (nothing is sent)
    chat_post_message one message to a Teams channel
    chat_send_mail    one plain-text email through Gmail

Security posture mirrors the other *-connect plugins: https only, fixed
vendor hosts, secrets only into the Authorization header, bodies capped,
no header injection (the Gmail envelope is built with the stdlib email
package; every recipient is validated), refusals audited as
custom.chat.refused. The network door is ONE function (_http_request) so
tests run offline against canned answers.
"""
import base64 as _b64
import json
import re
from email.message import EmailMessage
from urllib.parse import urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-chat-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
DETAIL_TEXT_CAP = 160
MAX_MESSAGE_CHARS = 40000      # outbound message / mail body cap
MAX_SUBJECT_CHARS = 500
MAX_RECIPIENTS = 50

_GRAPH_ID_RE = re.compile(r"^[A-Za-z0-9@._-]{1,200}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_NEWLINE_RE = re.compile(r"[\r\n]")

PROVIDERS = {
    "teams": {
        "label": "Microsoft Teams (Graph)", "secret": "microsoft_token",
        "format": "Graph access token with ChannelMessage.Send (plain text)",
        "base": "https://graph.microsoft.com",
        "test": ("GET", "v1.0/me", None),
    },
    "gmail": {
        "label": "Gmail", "secret": "google_token_gmail",
        "format": "OAuth access token with the gmail.send scope (plain text)",
        "base": "https://gmail.googleapis.com",
        "test": ("GET", "gmail/v1/users/me/profile", None),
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
        run_ctx.setdefault("vars", {})["chat"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.chat.refused", {"plugin": "chat-connect"})
    except Exception:  # noqa: BLE001 — the bell is best-effort
        pass


def _token(provider: str) -> str:
    spec = PROVIDERS[provider]
    try:
        raw = CTX.secret(spec["secret"]) or ""
    except Exception:  # noqa: BLE001 — unset secret
        raw = ""
    raw = raw.strip()
    if not raw:
        raise _Refused(f"secret '{spec['secret']}' is empty — set it on the "
                       "Plugins page")
    return raw


def _emails(raw, what: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.replace(";", ",").split(",")]
    if not isinstance(raw, list):
        raise _Refused(f"{what} must be a list of emails or a comma string")
    out = []
    for item in raw[:MAX_RECIPIENTS]:
        email = str(item or "").strip()
        if email and not _EMAIL_RE.match(email):
            raise _Refused(f"{what} entry is not an email address: {email[:60]!r}")
        if email:
            out.append(email)
    return out


def _single_email(value, what: str) -> str:
    emails = _emails(value, what)
    if len(emails) != 1:
        raise _Refused(f"{what} must be exactly one email address")
    return emails[0]


def _graph_ids(params: dict) -> tuple[str, str]:
    team_id = str(params.get("team_id") or "").strip()
    channel_id = str(params.get("channel_id") or "").strip()
    for ident, what in ((team_id, "team_id"), (channel_id, "channel_id")):
        if not ident or not _GRAPH_ID_RE.match(ident) or ".." in ident:
            raise _Refused(f"teams {what} is malformed: {ident[:40]!r}")
    return team_id, channel_id


def _text(params: dict) -> str:
    text = str(params.get("text") or "").strip()
    if not text:
        raise _Refused("'text' is required")
    if len(text) > MAX_MESSAGE_CHARS:
        raise _Refused(f"text is {len(text)} chars — cap is {MAX_MESSAGE_CHARS}")
    return text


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


def _call(provider: str, method: str, path: str, params: dict | None = None,
          data=None) -> tuple[bool, int, str]:
    method = str(method or "GET").upper()
    if method not in ("GET", "POST"):
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = str(path or "").lstrip("/")
    if ".." in clean_path or "\\" in clean_path or "%" in clean_path:
        raise _Refused("path contains forbidden characters")
    parsed = urlparse(PROVIDERS[provider]["base"])
    if parsed.scheme.lower() != "https":
        raise _Refused("provider base must be https")   # defense in depth
    url = f"{PROVIDERS[provider]['base']}/{clean_path}"
    token = _token(provider)
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    body = None
    if data is not None:
        if not isinstance(data, dict):
            raise _Refused("body must be a JSON object (dict)")
        body = json.dumps(data).encode()
        headers = {**headers, "Content-Type": "application/json"}
    status, text = _http_request(method, url, headers=headers,
                                 params={str(k): str(v)
                                         for k, v in (params or {}).items()},
                                 body=body)
    return 200 <= status < 300, status, text


def _parse_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def _finish(run_ctx: dict, ok: bool, provider: str, status: int, text: str,
            what: str) -> tuple[bool, str]:
    parsed = _parse_json(text)
    _store(run_ctx, {"provider": provider, "what": what, "ok": ok,
                     "status": status, "json": parsed, "text": text[:4096]})
    snippet = (text or "").replace("\n", " ").strip()[:DETAIL_TEXT_CAP]
    verdict = "ok" if ok else "failed"
    return ok, f"chat_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_chat_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {pid: {"label": spec["label"], "secret": spec["secret"],
                     "secret_format": spec["format"]}
               for pid, spec in PROVIDERS.items()}
    _store(run_ctx, {"providers": catalog})
    return True, (f"chat_connect: {len(catalog)} providers available "
                  f"({', '.join(sorted(catalog))}) -> {{chat.providers}}")


def action_chat_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"chat_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        method, path, extra = PROVIDERS[provider]["test"]
        ok, status, text = _call(provider, method, path, data=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"chat_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"chat_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, provider, status, text, "test")


def action_chat_post_message(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider != "teams":
        _emit_refused()
        return False, ("chat_connect: chat_post_message supports teams "
                       "(Slack -> slack-adapter; mail -> chat_send_mail)")
    try:
        text = _text(params)
        team_id, channel_id = _graph_ids(params)
        ok, status, resp = _call(
            provider, "POST",
            f"v1.0/teams/{team_id}/channels/{channel_id}/messages",
            data={"body": {"contentType": "text", "content": text}})
    except _Refused as refused:
        _emit_refused()
        return False, f"chat_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"chat_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, resp,
                                f"post {len(text)} char(s)")
    parsed = _parse_json(resp)
    ts = ""
    if isinstance(parsed, dict) and parsed.get("id"):
        ts = str(parsed["id"])[:60]
    if ts:
        try:
            run_ctx.setdefault("vars", {}).setdefault("chat", {})["message_ref"] = ts
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — message ref {ts}"
    return ok_detail, detail


def _mime_envelope(params: dict) -> bytes:
    to = _single_email(params.get("to"), "to")
    subject = str(params.get("subject") or "").strip()
    if not subject:
        raise _Refused("'subject' is required for chat_send_mail")
    if len(subject) > MAX_SUBJECT_CHARS or _NEWLINE_RE.search(subject):
        raise _Refused("subject is too long or contains newlines")
    text = str(params.get("text") or "").strip()
    if not text:
        raise _Refused("'text' is required for chat_send_mail")
    if len(text) > MAX_MESSAGE_CHARS:
        raise _Refused(f"text is {len(text)} chars — cap is {MAX_MESSAGE_CHARS}")
    from_ = str(params.get("from_") or "").strip() \
        or _cfg("default_from", "").strip()
    if from_ and not _EMAIL_RE.match(from_):
        raise _Refused(f"from_ is not an email address: {from_[:60]!r}")
    cc = _emails(params.get("cc"), "cc")
    msg = EmailMessage()
    if from_:
        msg["From"] = from_
    msg["To"] = to
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Subject"] = subject
    msg.set_content(text[:MAX_MESSAGE_CHARS])
    return msg.as_bytes()


def action_chat_send_mail(params: dict, run_ctx: dict) -> tuple[bool, str]:
    try:
        envelope = _mime_envelope(params)
    except _Refused as refused:
        _emit_refused()
        return False, f"chat_connect: refused — {refused.reason}"
    raw_b64 = _b64.urlsafe_b64encode(envelope).decode()
    try:
        ok, status, resp = _call("gmail", "POST", "gmail/v1/users/me/messages/send",
                                 data={"raw": raw_b64})
    except _Refused as refused:
        _emit_refused()
        return False, f"chat_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"chat_connect: gmail unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, "gmail", status, resp,
                                f"mail to {params.get('to', '')[:60]}")
    parsed = _parse_json(resp)
    if ok_detail and isinstance(parsed, dict) and parsed.get("id"):
        try:
            run_ctx.setdefault("vars", {}).setdefault("chat", {})["message_id"] = \
                str(parsed["id"])[:80]
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — gmail message id {parsed['id']}"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "chat-connect ready — Teams + Gmail (Slack lives in "
            "slack-adapter); set microsoft_token / google_token_gmail")


def on_unload(ctx) -> None:
    ctx.log("info", "chat-connect unloaded")
