# calendar-connect — Google Calendar, Outlook, Todoist behind one bridge

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). Calendars
and task lists of the three dominant platforms behind one uniform bridge.

## Providers

| Provider | Auth | Secret (Plugins page) | Fixed API host |
|---|---|---|---|
| Google Calendar | OAuth access token, scope `…/auth/calendar` | `google_token` = plain token | `www.googleapis.com` |
| Microsoft Outlook | Graph access token with `Calendars.ReadWrite` | `microsoft_token` = plain token | `graph.microsoft.com` |
| Todoist | API token (Bearer) | `todoist_token` = plain token | `api.todoist.com` |

Access tokens expire — the plugin consumes ready tokens from your OAuth
client / token manager; it never performs the interactive OAuth dance.

## Actions

| Action | Params | What it does |
|---|---|---|
| `cal_providers` | — | catalog + secret formats |
| `cal_test` | `provider` | cheap authenticated ping |
| `cal_list_events` | `provider` google\|outlook, `days?` (1..60, default 7), `start?` (YYYY-MM-DD), `calendar_id?` (google) | the window's events → `vars["calendar"]["json"]`; the detail lists the first five titles |
| `cal_create_event` | `provider`, `title`, `start`, `end?`, `timezone?`, `description?`, `attendees?` | Google / Outlook event; `htmlLink`/`webLink` → `vars["calendar"]["link"]` |
| `cal_add_task` | `content`, `due_string?` OR `due_date?`, `priority?` 1..4, `project_id?`, `description?` | Todoist task; `task_id` → `vars["calendar"]["task_id"]` |

Structured answer of every call: `vars["calendar"]` =
`{provider, what, ok, status, json, text}`.

`attendees` accepts a list of emails or a comma/semicolon-separated
string; every item is validated as an email address before it leaves.

Config keys (Plugins page): `default_calendar_id` (Google, default
`primary`), `default_timezone` (IANA, default `UTC`).

## Security posture

- https only, fixed vendor hosts, no redirects followed, 25 s timeout;
- secrets only into the Authorization header — never in details, logs or
  events;
- ISO date/datetime regex check on every window boundary, calendar_id /
  timezone / project_id allowlist regexes (no `..`, `%`, backslash);
- answers capped at 20 KB (the kernel's `ctx.http()` cap); refusals
  (unknown provider, missing secret, malformed date, bad id) emit
  `custom.calendar.refused`.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `www.googleapis.com`, `graph.microsoft.com`, `api.todoist.com` | the three vendor hosts |
| `secrets` | `google_token`, `microsoft_token`, `todoist_token` | credentials per provider |
| `fs` | false | no local files |
| `approvals` / `tasks` / `pride` / `ingest` | false | outbound bridge only |

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/calendar-connect/tests -q
```

## Notes

- Google token with the `calendar.events` scope is enough; Outlook token
  must carry `Calendars.ReadWrite` (delegated) — application tokens need
  a different Graph surface (organizer's mailbox), keep delegated here.
- Outlook uses `/me/calendarview` with `startDateTime`/`endDateTime`;
  Google uses `timeMin`/`timeMax` + `singleEvents=true` + `orderBy`.
- Todoist `due_string` is the natural-language form (`tomorrow 9am`,
  `every Friday`); pass `due_date` (YYYY-MM-DD) when you want a fixed
  day — the action refuses both at once.
