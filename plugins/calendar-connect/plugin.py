# Copyright (c) 2026 TarelGo. License: MIT.
"""TarelGo AIA — calendar-connect: calendars & tasks behind one bridge.

Providers (adapter rows, same shape as crm-connect):

    Google Calendar  Calendar API v3, OAuth access token (scope
                     https://www.googleapis.com/auth/calendar)
    Microsoft Outlook Microsoft Graph /v1.0 (Delegated Access token with
                     Calendars.ReadWrite)
    Todoist          REST v2, API token (Bearer)

Actions (all return (ok, detail), never raise):
    cal_providers    catalog + exact secret formats
    cal_test         cheap authenticated ping
    cal_list_events  next N days of one calendar (Google / Outlook)
    cal_create_event Google / Outlook event with attendees
    cal_add_task     Todoist task (content, natural-language due date)

Security posture mirrors crm-connect: https only, fixed vendor hosts,
secrets only into the Authorization header, answers capped at 20 KB,
ISO window sanity checks, every refusal audited as
custom.calendar.refused. The network door is ONE function
(_http_request) so tests run offline against canned answers.
"""
import json
import re
from urllib.parse import urlparse

import httpx

CTX = None

USER_AGENT = "TarelGo-AIA-calendar-connect/1.0.0 (+https://tarelgo.com)"
TIMEOUT_S = 25.0
RESPONSE_TEXT_CAP = 20480
DETAIL_TEXT_CAP = 160
MAX_DAYS = 60
MAX_ATTENDEES = 50
_MAX_TITLE = 400

_CALENDAR_ID_RE = re.compile(r"^[A-Za-z0-9.@_-]{1,120}$")
_TZ_RE = re.compile(r"^[A-Za-z0-9_+-]{1,40}(/[A-Za-z0-9_+-]{1,40})*$")
_ISO_HINT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$|^\d{4}-\d{2}-\d{2}T")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

PROVIDERS = {
    "google": {
        "label": "Google Calendar", "secret": "google_token",
        "format": "OAuth access token with the calendar scope (plain text)",
        "base": "https://www.googleapis.com",
        "test": ("GET", "calendar/v3/users/me/settings", {}),
    },
    "outlook": {
        "label": "Microsoft Outlook (Graph)", "secret": "microsoft_token",
        "format": "Microsoft Graph access token with Calendars.ReadWrite (plain text)",
        "base": "https://graph.microsoft.com",
        "test": ("GET", "v1.0/me", {}),
    },
    "todoist": {
        "label": "Todoist", "secret": "todoist_token",
        "format": "Todoist API token (plain text)",
        "base": "https://api.todoist.com",
        "test": ("GET", "rest/v2/tasks", {"limit": "1"}),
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
        run_ctx.setdefault("vars", {})["calendar"] = payload
    except Exception:  # noqa: BLE001 — vars are best-effort
        pass


def _emit_refused() -> None:
    if CTX is None:
        return
    try:
        CTX.event_emit("custom.calendar.refused", {"plugin": "calendar-connect"})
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


def _calendar_id(params: dict) -> str:
    cid = str(params.get("calendar_id") or "").strip() \
        or _cfg("default_calendar_id", "primary").strip() or "primary"
    if not _CALENDAR_ID_RE.match(cid):
        raise _Refused(f"calendar_id has characters outside the allowlist: "
                       f"{cid[:60]!r}")
    return cid


def _timezone(params: dict) -> str:
    tz = str(params.get("timezone") or "").strip() \
        or _cfg("default_timezone", "UTC").strip() or "UTC"
    if not _TZ_RE.match(tz):
        raise _Refused(f"tz has characters outside the allowlist: {tz[:40]!r}")
    return tz


def _iso_or_date(value: str, what: str) -> str:
    clean = str(value or "").strip()
    if not _ISO_HINT_RE.match(clean):
        raise _Refused(f"{what} must be an ISO date (YYYY-MM-DD) or datetime "
                       f"(YYYY-MM-DDTHH:MM) — got {clean[:40]!r}")
    if ".." in clean or "%" in clean:
        raise _Refused(f"{what} contains forbidden characters")
    return clean


def _attendees(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.replace(";", ",").split(",")]
    if not isinstance(raw, list):
        raise _Refused("attendees must be a list of emails or a comma string")
    emails = []
    for item in raw[:MAX_ATTENDEES]:
        email = str(item or "").strip()
        if email and not _EMAIL_RE.match(email):
            raise _Refused(f"attendee is not an email address: {email[:60]!r}")
        if email:
            emails.append(email)
    return emails


def _auth_headers(provider: str, token: str) -> dict:
    return {"Accept": "application/json",
            "Authorization": f"Bearer {token}"}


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
    if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        raise _Refused(f"method {method!r} is not allowed")
    clean_path = str(path or "").lstrip("/")
    if ".." in clean_path or "\\" in clean_path or "%" in clean_path:
        raise _Refused("path contains forbidden characters")
    parsed = urlparse(PROVIDERS[provider]["base"])
    if parsed.scheme.lower() != "https":
        raise _Refused("provider base must be https")   # defense in depth
    url = f"{PROVIDERS[provider]['base']}/{clean_path}"
    token = _token(provider)
    body = None
    headers = _auth_headers(provider, token)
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
    return ok, f"calendar_connect: {provider} {what} — HTTP {status} ({verdict})" \
               + (f" — {snippet}" if snippet and not ok else "")


# ---------------------------------------------------------------- actions
def action_cal_providers(params: dict, run_ctx: dict) -> tuple[bool, str]:
    catalog = {pid: {"label": spec["label"], "secret": spec["secret"],
                     "secret_format": spec["format"]}
               for pid, spec in PROVIDERS.items()}
    _store(run_ctx, {"providers": catalog})
    return True, (f"calendar_connect: {len(catalog)} providers available "
                  f"({', '.join(sorted(catalog))}) -> {{calendar.providers}}")


def action_cal_test(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"calendar_connect: unknown provider {provider[:40]!r} — " \
                      f"supported: {', '.join(sorted(PROVIDERS))}"
    try:
        method, path, extra = PROVIDERS[provider]["test"]
        ok, status, text = _call(provider, method, path, params=extra)
    except _Refused as refused:
        _emit_refused()
        return False, f"calendar_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"calendar_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    return _finish(run_ctx, ok, provider, status, text, "test")


def action_cal_list_events(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in PROVIDERS:
        _emit_refused()
        return False, f"calendar_connect: unknown provider {provider[:40]!r}"
    if provider == "todoist":
        return False, ("calendar_connect: todoist is task-only — use "
                       "cal_add_task")
    days = max(1, min(_int_or(params.get("days"), 7), MAX_DAYS))
    start = str(params.get("start") or "").strip()
    try:
        import datetime as _dt
        base_day = (_dt.date.fromisoformat(start) if start else _dt.date.today())
        end_day = base_day + _dt.timedelta(days=days)
        start_iso = base_day.isoformat() + "T00:00:00Z"
        end_iso = end_day.isoformat() + "T23:59:59Z"
    except ValueError:
        _emit_refused()
        return False, f"calendar_connect: 'start' must be YYYY-MM-DD — got {start[:40]!r}"
    try:
        if provider == "google":
            cid = _calendar_id(params)
            ok, status, text = _call(
                provider, "GET",
                f"calendar/v3/calendars/{cid}/events",
                params={"timeMin": start_iso, "timeMax": end_iso,
                        "singleEvents": "true", "orderBy": "startTime",
                        "maxResults": "50"})
        else:   # outlook
            ok, status, text = _call(
                provider, "GET", "v1.0/me/calendarview",
                params={"startDateTime": start_iso, "endDateTime": end_iso,
                        "$top": "50"})
    except _Refused as refused:
        _emit_refused()
        return False, f"calendar_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"calendar_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"events {start_iso[:10]}..{end_iso[:10]}")
    parsed = _parse_json(text) if ok_detail else None
    if provider == "google" and isinstance(parsed, dict):
        items = parsed.get("items") or []
        titles = [str(it.get("summary") or "(no title)") for it in items[:5]]
        return True, f"calendar_connect: {provider} {days} day(s) — " \
                      f"{len(items)} event(s): {', '.join(titles)[:120]} -> {{calendar.json}}"
    if provider == "outlook" and isinstance(parsed, dict):
        items = parsed.get("value") or []
        titles = [str(it.get("subject") or "(no subject)") for it in items[:5]]
        return True, f"calendar_connect: {provider} {days} day(s) — " \
                      f"{len(items)} event(s): {', '.join(titles)[:120]} -> {{calendar.json}}"
    return ok_detail, detail


def _event_window(params: dict) -> tuple[str, str]:
    start = _iso_or_date(params.get("start"), "start")
    end = str(params.get("end") or "").strip()
    end = _iso_or_date(end, "end") if end else start
    return start, end


def _google_event_body(params: dict) -> dict:
    start, end = _event_window(params)
    body: dict = {
        "summary": str(params.get("title") or "").strip()[:_MAX_TITLE],
        "start": {"dateTime": start, "timeZone": _timezone(params)},
        "end": {"dateTime": end, "timeZone": _timezone(params)},
    }
    description = str(params.get("description") or "").strip()
    if description:
        body["description"] = description[:4000]
    emails = _attendees(params.get("attendees"))
    if emails:
        body["attendees"] = [{"email": e} for e in emails]
    if not body["summary"]:
        raise _Refused("'title' is required for cal_create_event")
    return body


def _outlook_event_body(params: dict) -> dict:
    start, end = _event_window(params)
    title = str(params.get("title") or "").strip()[:_MAX_TITLE]
    if not title:
        raise _Refused("'title' is required for cal_create_event")
    tz = _timezone(params)
    body: dict = {
        "subject": title,
        "start": {"dateTime": start, "timeZone": tz},
        "end": {"dateTime": end, "timeZone": tz},
    }
    description = str(params.get("description") or "").strip()
    if description:
        body["body"] = {"contentType": "text", "content": description[:4000]}
    emails = _attendees(params.get("attendees"))
    if emails:
        body["attendees"] = [{"emailAddress": {"address": e},
                              "type": "required"} for e in emails]
    return body


def action_cal_create_event(params: dict, run_ctx: dict) -> tuple[bool, str]:
    provider = str(params.get("provider") or "").strip().lower()
    if provider not in ("google", "outlook"):
        _emit_refused()
        return False, ("calendar_connect: cal_create_event supports google "
                       "and outlook (todoist tasks -> cal_add_task)")
    try:
        body = _google_event_body(params) if provider == "google" \
            else _outlook_event_body(params)
        if provider == "google":
            cid = _calendar_id(params)
            ok, status, text = _call(
                provider, "POST", f"calendar/v3/calendars/{cid}/events",
                data=body)
        else:
            ok, status, text = _call(provider, "POST", "v1.0/me/events",
                                     data=body)
    except _Refused as refused:
        _emit_refused()
        return False, f"calendar_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"calendar_connect: {provider} unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, provider, status, text,
                                f"create event {body.get('summary') or body.get('subject', '')[:60]}")
    parsed = _parse_json(text) if ok_detail else None
    link = ""
    if isinstance(parsed, dict):
        link = str(parsed.get("htmlLink") or parsed.get("webLink")
                   or parsed.get("id") or "")[:200]
    if link:
        try:
            run_ctx.setdefault("vars", {}).setdefault("calendar", {})["link"] = link
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
        return True, f"{detail} — {link}"
    return ok_detail, detail


def action_cal_add_task(params: dict, run_ctx: dict) -> tuple[bool, str]:
    content = str(params.get("content") or "").strip()
    if not content:
        return False, "calendar_connect: 'content' is required for cal_add_task"
    body: dict = {"content": content[:500]}
    due_string = str(params.get("due_string") or "").strip()
    due_date = str(params.get("due_date") or "").strip()
    if due_string and due_date:
        return False, ("calendar_connect: pass either due_string "
                       "(natural language) or due_date (YYYY-MM-DD), not both")
    if due_date:
        _iso_or_date(due_date, "due_date")
        body["due_date"] = due_date
    elif due_string:
        body["due_string"] = due_string[:120]
    priority = _int_or(params.get("priority"), 0)
    if priority:
        if not 1 <= priority <= 4:
            return False, "calendar_connect: priority must be 1..4 (Todoist scale)"
        body["priority"] = priority
    project_id = str(params.get("project_id") or "").strip()
    if project_id:
        if not re.match(r"^[A-Za-z0-9]{1,64}$", project_id):
            _emit_refused()
            return False, "calendar_connect: project_id looks malformed"
        body["project_id"] = project_id
    description = str(params.get("description") or "").strip()
    if description:
        body["description"] = description[:4000]
    try:
        ok, status, text = _call("todoist", "POST", "rest/v2/tasks", data=body)
    except _Refused as refused:
        _emit_refused()
        return False, f"calendar_connect: refused — {refused.reason}"
    except Exception as exc:  # noqa: BLE001 — network errors are results
        return False, f"calendar_connect: todoist unreachable — " \
                      f"{type(exc).__name__}: {exc}"[:240]
    ok_detail, detail = _finish(run_ctx, ok, "todoist", status, text,
                                f"add task {content[:60]}")
    parsed = _parse_json(text) if ok_detail else None
    if isinstance(parsed, dict) and parsed.get("id"):
        try:
            run_ctx.setdefault("vars", {}).setdefault("calendar", {})["task_id"] = \
                str(parsed["id"])[:64]
        except Exception:  # noqa: BLE001 — vars are best-effort
            pass
    return ok_detail, detail


# -------------------------------------------------------------- lifecycle
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.log("info", "calendar-connect ready — Google Calendar, Outlook, "
            "Todoist; set google_token / microsoft_token / todoist_token")


def on_unload(ctx) -> None:
    ctx.log("info", "calendar-connect unloaded")
