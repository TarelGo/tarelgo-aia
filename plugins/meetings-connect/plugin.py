# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — meetings-connect: Zoom, Google Meet, Microsoft Teams
behind one bridge.

Providers (adapter rows):

    Zoom          Server-to-Server OAuth access token (Bearer), POST
                  /v2/users/me/meetings with topic/start_time/duration
    Google Meet   a Calendar API event with conferenceData createRequest
                  (conferenceSolutionKey hangoutsMeet) — the Meet link
                  comes back in hangoutLink / conferenceData entryPoints
    Microsoft     Graph POST /v1.0/me/onlineMeetings — the answer carries
    Teams         joinWebUrl

Actions (all return (ok, detail), never raise):
    meet_providers    catalog + exact secret formats
    meet_test         cheap authenticated ping (nothing is created)
    meet_create       one meeting on any provider; join URL ->
                      vars["meetings"]["join_url"]

Security posture mirrors the other *-connect plugins: https only, fixed
vendor hosts, secrets only into the Authorization header, ISO windows
regex-checked, Meet requestIds derived from the topic + a random nonce
(collision-safe, no replay of stale ids), every refusal audited as
custom.meetings.refused. The network door is ONE function
(_http_request) so tests run offline against canned answers.
"""
import datetime as _dt
import json
import re
import secrets as _pysecrets

import httpx
from urllib.parse import urlparse

CTX = None

USER_AGENT = "TarelGo-AIA-meetings-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
DETAIL_TEXT_CAP = 160
MAX_TOPIC = 200

_TZ_RE = re.compile(r"^[A-Za-z0-9_+-]{1,40}(/[A-Za-z0-9_+-]{1,40})*$")
_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:?\d{2})?$")
_CALENDAR_ID_RE = re.compile(r"^[A-Za-z0-9.@_-]{1,120}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9-]{8,64}$")

PROVIDERS = {
    "zoom": {
        "label": "Zoom", "secret": "zoom_token",
        "format": "Server-to-Server OAuth access token (plain text)",
        "base": "https://api.zoom.us",
        "test": ("GET", "v2/users/me", None),
    },
    "google_meet": {
        "label": "Google Meet (via Calendar)", "secret": "google_token_meet",
        "format": "OAuth access token with the calendar scope (plain text)",
        "base": "https://www.googleapis.com",
        "test": ("GET", "calendar/v3/users/me/settings", None),
    },
    "teams": {
        "label": "Microsoft Teams (onlineMeetings)", "secret": "microsoft_token_meet",
        "format": "Graph access token with OnlineMeetings.ReadWrite (plain text)",
        "base": "https://graph.microsoft.com",
        "test": ("GET", "v1.0/me", None),
    },
}


class _Refused(Exception):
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
        run_ctx.setdefault("vars", {})["meetings"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.meetings.refused", {"plugin": "meetings-connect"})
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


def _topic(params: dict) -> str:
    topic = str(params.get("topic") or "").strip()
    if not topic:
        raise _Refused("'topic' is required for meet_create")
    return topic[:MAX_TOPIC]


def _timezone(params: dict) -> str:
    tz = str(params.get("timezone") or "").strip() \
        or _cfg("default_timezone", "UTC").strip() or "UTC"
    if not _TZ_RE.match(tz):
        raise _Refused(f"tz has characters outside the allowlist: {tz[:40]!r}")
    return tz


def _duration(params: dict) -> int:
    return max(5, min(_int_or(params.get("duration_min"),
                              _int_or(_cfg("default_duration_min", "30"), 30)),
                      480))


def _iso_datetime(value, what: str) -> str:
    clean = str(value or "").strip()
    if not _ISO_RE.match(clean):
        raise _Refused(f"{what} must be an ISO datetime like "
                       f"2026-12-30T09:00:00Z or 2026-12-30T09:00+03:00 — "
                       f"got {clean[:40]!r}")
    return clean


def _end_iso(params: dict, start: str) -> str:
    end = str(params.get("end") or "").strip()
    if end:
        return _iso_datetime(end, "end")
    minutes = _duration(params)
    norm = start
    if re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$", norm):
        norm += ":00"
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    elif re.match(r".*[+-]\d{4}$", norm):
        norm = norm[:-5] + norm[-4:-2] + ":" + norm[-2:]
    try:
        base = _dt.datetime.fromisoformat(norm)
    except ValueError:
        raise _Refused(f"start datetime is not parseable: {start[:40]!r}") \
            from None
    return (base + _dt.timedelta(minutes=minutes)).isoformat()


def _calendar_id() -> str:
    cid = _cfg("gcal_calendar_id", "primary").strip() or "primary"
    if not _CALENDAR_ID_RE.match(cid):
        raise _Refused(f"gcal_calendar_id has characters outside the "
                       f"allowlist: {cid[:60]!r}")
    return cid


def _meet_request_id(topic: str) -> str:
    nonce = _pysecrets.token_hex(8)
    raw = re.sub(r"[^A-Za-z0-9]", "-", topic.lower())[:32].strip("-")
    raw = raw or "meeting"
    rid = f"aia-{raw}-{nonce}"[:64]
    if not _REQUEST_ID_RE.match(rid):
        rid = f"aia-{nonce}"
    return rid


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


def _call(provider: str, method: str, path: str, data=None,
          params: dict | None = None) -> tuple[bool, int, str]:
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
    headers = {"Accept": "application/json",
               "Authorization": f"Bearer {_token(provider)}"}
    body = None
    if data is not None:
        if not isinstance(data, dict):
            raise _Refused("body must be a JSON object (dict)")
        body = json.dumps(data).encode()
        headers = {**headers, "Content-Type": "application/json"}
    status, text = _http_request(method, url, headers=headers, body=body,
                                 params={str(k): str(v)
                                         for k, v in (params or {}).items()})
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
    return ok, f"meetings_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_meet_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {pid: {"label": spec["label"], "secret": spec["secret"],
                     "secret_format": spec["format"]}
               for pid, spec in PROVIDERS.items()}
    _store(run_ctx, {"providers": catalog})
    return True, (f"meetings_connect: {len(catalog)} providers available "
                  f"({', '.join(sorted(catalog))}) -> {{meetings.providers}}")


def action_meet_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"meetings_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        method, path, extra = PROVIDERS[provider]["test"]
        ok, status, text = _call(provider, method, path)
    except _Refused as refused:
        _emit_refused()
        return False, f"meetings_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"meetings_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, provider, status, text, "test")


def _zoom_body(params: dict, topic: str) -> dict:
    start = _iso_datetime(params.get("start"), "start")
    body: dict = {
        "topic": topic,
        "type": 2,                       # scheduled meeting
        "start_time": start,
        "duration": _duration(params),
        "timezone": _timezone(params),
    }
    agenda = str(params.get("agenda") or "").strip()
    if agenda:
        body["agenda"] = agenda[:2000]
    return body


def _google_meet_body(params: dict, topic: str) -> dict:
    start = _iso_datetime(params.get("start"), "start")
    end = _end_iso(params, start)
    tz = _timezone(params)
    body: dict = {
        "summary": topic,
        "start": {"dateTime": start, "timeZone": tz},
        "end": {"dateTime": end, "timeZone": tz},
        "conferenceData": {
            "createRequest": {
                "requestId": _meet_request_id(topic),
                "conferenceSolutionKey": {"type": "hangoutsMeet"},
            }},
    }
    attendees = params.get("attendees")
    if attendees:
        if isinstance(attendees, str):
            attendees = [a.strip() for a in attendees.split(",") if a.strip()]
        emails = []
        for item in attendees[:50]:
            email = str(item or "").strip()
            if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
                raise _Refused(f"attendee is not an email address: {email[:60]!r}")
            if email:
                emails.append({"email": email})
        if emails:
            body["attendees"] = emails
    return body


def _teams_body(params: dict, topic: str) -> dict:
    start = _iso_datetime(params.get("start"), "start")
    end = _end_iso(params, start)
    return {"subject": topic, "startDateTime": start, "endDateTime": end}


def action_meet_create(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in ("zoom", "google_meet", "teams"):
        _emit_refused()
        return False, f"meetings_connect: unknown provider {provider[:40]!r}"
    try:
        topic = _topic(params)
        if provider == "zoom":
            ok, status, text = _call(provider, "POST", "v2/users/me/meetings",
                                     data=_zoom_body(params, topic))
        elif provider == "google_meet":
            cid = _calendar_id()
            ok, status, text = _call(
                provider, "POST",
                f"calendar/v3/calendars/{cid}/events",
                data=_google_meet_body(params, topic),
                params={"conferenceDataVersion": "1"})
        else:
            ok, status, text = _call(provider, "POST", "v1.0/me/onlineMeetings",
                                     data=_teams_body(params, topic))
    except _Refused as refused:
        _emit_refused()
        return False, f"meetings_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"meetings_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"create {topic[:60]}")
    parsed = _parse_json(text) if ok_detail else None
    join_url = ""
    if isinstance(parsed, dict):
        join_url = str(parsed.get("join_url")           # zoom
                       or parsed.get("hangoutLink")     # google meet
                       or parsed.get("joinWebUrl")      # teams
                       or "")[:300]
    if join_url:
        try:
            run_ctx.setdefault("vars", {}).setdefault("meetings", {})["join_url"] = join_url
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — join {join_url}"
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "meetings-connect ready — Zoom, Google Meet, Teams; "
            "set zoom_token / google_token_meet / microsoft_token_meet")


def on_unload(ctx) -> None:
    ctx.log("info", "meetings-connect unloaded")
