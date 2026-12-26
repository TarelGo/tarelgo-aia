# collab-connect — Trello, Notion, Miro behind one bridge

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). The three
collaboration boards from the integrations shortlist behind one uniform
bridge: create a card / page / sticky, search, and hit any documented
endpoint through the generic call.

## Providers

| Provider | Auth | Secret (Plugins page) | Fixed API host |
|---|---|---|---|
| Trello | key + token in query (the REST v1 server-script auth Trello documents) | `trello_creds` = `{"key": "...", "token": "..."}` | `api.trello.com` |
| Notion | integration token (Bearer) + `Notion-Version` header | `notion_token` = plain `ntn_...` | `api.notion.com` |
| Miro | OAuth access token (Bearer) | `miro_token` = plain token | `api.miro.com` |

Config key: `notion_version` (default `2022-06-11`, must be YYYY-MM-DD).

## Actions

| Action | Params | What it does |
|---|---|---|
| `collab_providers` | — | catalog + secret formats |
| `collab_test` | `provider` | cheap authenticated ping (creates NOTHING) |
| `collab_call` | `provider`, `method`, `path`, `params?`, `data?` | one call to ANY documented endpoint |
| `collab_create_item` | `provider`, `text`; trello: `id_list` (+ `desc?`); notion: `parent_id` + `properties?` + `as_page_content?`; miro: `board_id` + `position?` | creates the item; new id → `vars["collab"]["item_id"]` |
| `collab_search` | `provider`, `query`; miro also `board_id` | Trello global card search / Notion workspace search / Miro board items → `vars["collab"]["result"]` |

Structured answer of every call: `vars["collab"]` =
`{provider, what, ok, status, json, text}`.

## Security posture

- https only on the three fixed vendor hosts, no redirects followed,
  25 s timeout;
- secrets only into headers — EXCEPT the Trello key+token pair, which
  travels in the query string BY THE VENDOR'S OWN DOCUMENTED DESIGN
  (REST v1 server-script auth); the request URL is therefore NEVER
  echoed into details, logs or events — callers only see the status and
  the answer body;
- Trello list/card ids, Notion uuids, Miro board ids and the
  Notion-Version header are allowlist-validated; paths reject `..`, `%`
  and backslashes;
- refusals (unknown provider, missing/malformed secret, bad path, bad
  id) emit `custom.collab.refused`.

## Example

```json
{"act": "collab_create_item",
 "params": {"provider": "trello", "id_list": "…",
            "text": "Deploy the integrations wave", "desc": "{llm_output}"}}
```

```json
{"act": "collab_search",
 "params": {"provider": "notion", "query": "meeting notes"}}
```

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/collab-connect/tests -q
```

## Notes

- Notion pages inherit the parent — `parent_id` is a page or database
  id; when `as_page_content` is set, the `text` lands as a paragraph
  block child instead of a property.
- Miro sticky content is capped at 600 chars by this bridge (the vendor
  UI limit is similar); pass `position` as `{"x": 0, "y": 0}`-style
  coordinates (clamped to ±100 000).
- Tokens expire: keep `oauth-token-manager` fresh on the client side and
  paste a new token here when the 401s start.
