# meetings-connect — Zoom, Google Meet, Teams behind one bridge

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). One
Action-Tree node to create a meeting on any of the three dominant
platforms; the join URL always lands in `vars["meetings"]["join_url"]`.

## Providers

| Provider | How | Secret (Plugins page) | Fixed API host |
|---|---|---|---|
| Zoom | Server-to-Server OAuth token, `POST /v2/users/me/meetings` | `zoom_token` = plain token | `api.zoom.us` |
| Google Meet | a Calendar event with `conferenceData createRequest` (hangoutsMeet) | `google_token_meet` = plain calendar token | `www.googleapis.com` |
| Microsoft Teams | Graph `POST /v1.0/me/onlineMeetings` | `microsoft_token_meet` = plain Graph token | `graph.microsoft.com` |

## Actions

| Action | Params | What it does |
|---|---|---|
| `meet_providers` | — | catalog + secret formats |
| `meet_test` | `provider` | cheap authenticated ping (creates NOTHING) |
| `meet_create` | `provider`, `topic`, `start` (ISO), `end?`, `duration_min?` (5..480), `timezone?`, zoom: `agenda?`; google_meet: `attendees?` | creates the meeting; join URL → `vars["meetings"]["join_url"]` |

Structured answer of every call: `vars["meetings"]` =
`{provider, what, ok, status, json, text}`.

Join URL detection per provider: Zoom `join_url`, Google Meet
`hangoutLink`, Teams `joinWebUrl`.

Config keys: `default_timezone` (IANA, default `UTC`),
`default_duration_min` (default 30), `gcal_calendar_id` (default
`primary`).

## Security posture

- https only on the three fixed vendor hosts, no redirects followed,
  25 s timeout;
- secrets only into the Authorization header — never in details, logs
  or events;
- start/end windows are regex-checked ISO datetimes; timezone and
  calendar ids are allowlist-validated; the Meet `requestId` is derived
  from the topic + a random nonce (collision-safe, no stale replay);
- refusals (unknown provider, missing secret, malformed window) emit
  `custom.meetings.refused`.

## Example

```json
{"act": "meet_create",
 "params": {"provider": "google_meet", "topic": "Weekly sync",
            "start": "2026-12-30T09:00:00Z", "duration_min": 45,
            "timezone": "Europe/Moscow"}}
```

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/meetings-connect/tests -q
```

## Notes

- Zoom Server-to-Server OAuth tokens expire — regenerate via your
  Server-to-Server app; `oauth-token-manager` can keep a
  client_credentials flow fresh on its side.
- Google Meet rides the Calendar API: the token needs the calendar
  scope, and the Meet link appears after the event is created
  (`hangoutLink`).
- Teams `onlineMeetings` requires `OnlineMeetings.ReadWrite` (delegated
  org policy permitting); application-only tokens need policy
  configuration on the tenant side.
