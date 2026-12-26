# projects-connect

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Three work trackers behind one hardened AIA bridge — the projects
edition of the user-ordered integrations wave.

## Providers

| Tracker | Secret | Auth |
|---|---|---|
| Jira Cloud | `jira_creds` — JSON `{site, email, api_token}` | HTTP basic on `https://<site>/rest/api/3` |
| Asana | `asana_token` — plain personal access token | Bearer on `https://app.asana.com/api/1.1` |
| Monday.com | `monday_token` — plain API token v2 | Bearer + GraphQL on `https://api.monday.com/v2` |

## Actions

- `pr_providers` — the catalog + the exact secret format → `projects.providers`
- `pr_test` — cheap authenticated ping (Jira `myself`, Asana `users/me`, Monday `{ me { name } }`)
- `pr_call` — generic bridge: `{provider, method, path, params, data}` → `projects.result`
- `pr_create_item` — Jira issue (`project` key + `issue_type`), Asana task (`projects` gids), Monday item (`board_id`, optional `group_id` / `column_values`) → `projects.item_id`
- `pr_search` — Jira JQL (`search/jql`, fields pinned), Asana workspace tasks search, Monday `items_page` → `projects.result`

## Tree example

```json
{"act": "pr_create_item",
 "params": {"provider": "jira", "title": "Ship the connector",
            "project": "AIA", "issue_type": "Task"}}
```

## Security

- https only; the Jira `site` must be a bare host (no path, no userinfo);
- Monday GraphQL queries are built through `_gql` with json.dumps —
  board ids and titles travel as typed GraphQL VARIABLES, never as
  interpolated strings;
- secrets live in the Fernet store, decrypted only at call time, never
  echoed in details, logs or events;
- paths allowlisted (no `..`/`%`), bodies capped at 64 KB, answers at
  20 KB; refusals audited as `custom.projects.refused`.
