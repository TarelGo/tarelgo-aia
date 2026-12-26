# servicedesk-connect

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Three service desks behind one hardened AIA bridge — the support edition
of the user-ordered integrations wave.

## Providers

| Desk | Secret | Auth |
|---|---|---|
| Zendesk | `zendesk_creds` — JSON `{subdomain, email, api_token}` | HTTP basic `<email>/token:<api_token>` on `https://<subdomain>.zendesk.com/api/v2` |
| Freshdesk | `freshdesk_creds` — JSON `{subdomain, api_key}` | HTTP basic `<api_key>:X` on `https://<subdomain>.freshdesk.com/api/v2` |
| Intercom | `intercom_token` — plain access token | Bearer on `https://api.intercom.io` |

## Actions

- `sd_providers` — the catalog + the exact secret format per desk → `servicedesk.providers`
- `sd_test` — cheap authenticated ping (tickets page / admins)
- `sd_call` — generic bridge: `{provider, method, path, params, data}` → `servicedesk.result`
- `sd_create_ticket` — pre-mapped create (Zendesk `tickets.json`, Freshdesk `tickets`, Intercom `tickets`); subject/body or a raw `data` payload → `servicedesk.ticket_id`
- `sd_search` — pre-mapped search (Zendesk `search.json`, Freshdesk `search/tickets` with quoting/escaping, Intercom `contacts/search`) → `servicedesk.result`

## Tree example

```json
{"act": "sd_create_ticket",
 "params": {"provider": "zendesk",
            "subject": "AIA incident 42",
            "body": "The nightly run failed twice in a row."}}
```

## Security

- https only, subdomain hosts validated (hostname regex, no userinfo);
- secrets live in the Fernet store and are decrypted only at call time;
  they never appear in details, logs or events;
- paths allowlisted (no `..`/`%`), bodies capped at 64 KB, answers capped
  at 20 KB, search queries escaped before they enter vendor query syntax;
- refusals audited as `custom.servicedesk.refused`.
