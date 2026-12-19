# TEMPLE_REMOTE_API.md — the remote memory contract (v1)

This is the contract the Temple **remote** driver speaks, and the spec a
standalone Temple memory server will implement. It is deliberately small:
four required operations, two optional maintenance extensions, one record
format. A working reference implementation (Python stdlib, ~100 lines)
ships at [`examples/temple_remote_ref.py`](examples/temple_remote_ref.py);
a dependency-free client for external agents at
[`temple_client.py`](temple_client.py).

> Design rule: the endpoint is a **dumb warehouse**. It stores, matches and
> serves records. It does not rank, redact, interpret permissions or decide
> what is forgotten — Temple (the plugin) owns every policy. Keep this line
> and any conforming server is swappable.

## Transport & auth

- Base URL: admin-configured (`remote_url`), e.g. `http://127.0.0.1:9411`.
- Auth: `Authorization: Bearer <token>` on EVERY request. The token is
  stored as the plugin secret `remote_token` (Fernet-encrypted at rest).
- **Fail-closed** (contract, not advice):
  - no/empty `remote_token` secret → the driver refuses to start;
  - connection error or timeout → the driver reports
    `memory backend unreachable` and the action fails;
  - `401`/`403` → loud auth error, no retries, no fallback to another
    driver. Temple never silently downgrades storage.
- Non-local hosts must also be added to the plugin's `network` permissions
  (the manifest is the auditable source of what Temple may call).

## Record format

```json
{
  "id": "tm-8f2c04a1b2c3",
  "content": "the fragment text (≤ 8000 chars)",
  "meta": {"ns": "agent:2", "kind": "fact", "tags": [], "confidence": 0.7,
           "checksum": "…", "node_tgid": "tga_XXXXXXXX"},
  "created_at": "2026-12-19T12:00:00Z",
  "expires_at": ""
}
```

`id`, `created_at`, `meta` supplied by the client are honored verbatim
(migration replays history unchanged). `expires_at: ""` means "no TTL".
The server MAY garbage-collect expired records at its own pace.

## Required operations

### PUT /mem — store (upsert)

```bash
curl -X PUT http://127.0.0.1:9411/mem \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"id":"tm-abc","content":"the pride hunts at dawn",
       "meta":{"ns":"agent:2","kind":"fact","checksum":"…"},
       "created_at":"2026-12-19T12:00:00Z","expires_at":""}'
```

`201` (created) or `200` (replaced):

```json
{"ok": true, "id": "tm-abc"}
```

Idempotent: PUT with the same `id` replaces the record in full.

### GET /recall?q=…&limit=50[&ns=…][&kind=…] — dumb candidates

```bash
curl "http://127.0.0.1:9411/recall?q=dawn&limit=50&ns=agent%3A2" \
  -H "Authorization: Bearer $TOKEN"
```

```json
{"ok": true, "items": [ {"id": "…", "content": "…", "meta": {…},
                         "created_at": "…", "expires_at": ""} ]}
```

- `q` is a plain text query; the server applies ITS OWN rough text matching
  (substring/token overlap is enough) and returns at most `limit` records.
- Ranking quality is NOT the server's problem: the plugin re-scores every
  candidate with its shared scorer + recency blend and cuts to top-K.
- Optional filters: `ns` (exact namespace), `kind` (exact `meta.kind`).

### DELETE /mem/:id — forget

```bash
curl -X DELETE "http://127.0.0.1:9411/mem/tm-abc" -H "Authorization: Bearer $TOKEN"
```

```json
{"ok": true, "forgotten": true}
```

`forgotten: false` when the id was already gone (still `200`).

### GET /ping — liveness

```bash
curl http://127.0.0.1:9411/ping -H "Authorization: Bearer $TOKEN"
```

```json
{"ok": true, "driver": "my-memory-1.0", "count": 1234}
```

`count` is optional but recommended (it feeds the panel and the switch guard).

## Optional maintenance extensions

Temple degrades loudly (and honestly) when these are absent; the reference
server implements them all.

| Operation | Purpose |
|---|---|
| `GET /mem?limit=1000[&ns=…]` → `{"items": [...]}` | full scan — snapshots, confession, warden, migrate |
| `GET /mem/:id` → `{"mem": {...}}` | fetch one record |
| `PUT /mem` with an existing id + new content/meta | amend (the previous checksum stays on the client side) |
| `DELETE /mem/:id?purge=1` | the Pyre: the server SHOULD overwrite before delete if its storage allows |
| `DELETE /mem?all=1` → `{"wiped": n}` | wipe (migrate `purge:true`) |
| `POST /mem/touch` `{"ids": [...]}` | recall bookkeeping (`recall_count`, `last_recall_at`) |
| `POST /mem/expire` → `{"expired": n}` | TTL sweep on demand |

## Error codes

| Status | Meaning | Temple's behavior |
|---|---|---|
| `401` / `403` | bad token | loud `DriverAuthError`, the action fails |
| `404` | unknown id (GET) | treated as "not found" |
| any other non-2xx | server-side problem | loud `DriverError` with the status |
| connection error / timeout | backend down | `memory backend unreachable: …` |

## Versioning

`v1` is frozen by this document. Additions must be backward-compatible and
OPTIONAL for the client (new optional params, new response fields). The
server advertises itself via `GET /ping → driver: "<name>-<version>"`.
