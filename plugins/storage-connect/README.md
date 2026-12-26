# storage-connect — Google Drive, Dropbox, OneDrive behind one bridge

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). Cloud
storage for Action Trees: list folders, write reports, read back
snapshots — text and JSON only, with explicit caps.

## Providers

| Provider | Auth | Secret (Plugins page) | Hosts |
|---|---|---|---|
| Google Drive | OAuth token with `drive.file` | `google_token_drive` = plain token | `www.googleapis.com` |
| Dropbox | OAuth token with `files.content.read/write` | `dropbox_token` = plain token | `api.dropboxapi.com` + `content.dropboxapi.com` |
| OneDrive | Graph token with `Files.ReadWrite` | `microsoft_token_drive` = plain token | `graph.microsoft.com` |

## Actions

| Action | Params | What it does |
|---|---|---|
| `store_providers` | — | catalog + secret formats |
| `store_test` | `provider` | cheap account/about ping (no file data) |
| `store_list` | `provider`, gdrive: `folder_id?`; dropbox: `path?`; onedrive: `item_id?` or root; `limit?` | one page of folder entries → `vars["storage"]["json"]` |
| `store_put_text` | `provider`, `text`, gdrive: `path` (leaf name) + `folder_id?`; dropbox: `path=/dir/file.txt`; onedrive: `path` or `item_id`; `content_type?` | create/overwrite; file id → `vars["storage"]["file_id"]` |
| `store_get_text` | `provider`, gdrive: `file_id`; dropbox: `path`; onedrive: `path` or `item_id` | read back (capped) → `vars["storage"]["text"]` |

Structured answer of every call: `vars["storage"]` =
`{provider, what, ok, status, json, text}`.

Config keys: `max_put_bytes` (default 100 000; hard clamp 10 KB..1 MB),
`default_list_limit` (default 25, 1..200).

## Scope honesty

This is a bridge for **Action-Tree-sized text**: reports, snapshots,
hand-off notes, agent-to-agent dropboxes. It is NOT a sync client —
binaries, big media and streaming uploads do not pass through a 20 KB
capped answer channel. `store_get_text` returns at most the kernel's
20 KB answer cap.

## Security posture

- https only on the four fixed vendor hosts, no redirects followed,
  30 s timeout;
- secrets only into the Authorization header (Dropbox additionally into
  the `Dropbox-API-Arg` JSON header, itself capped at 4 KB);
- paths are allowlist-validated PER provider (no `..`, no `%`, no
  CR/LF, no backslash), Drive names are leaf-only, Graph ids regex-
  checked;
- refusals (unknown provider, missing secret, oversized payload, bad
  path) emit `custom.storage.refused`.

## Example

```json
{"act": "store_put_text",
 "params": {"provider": "dropbox", "path": "/aia/nightly/status.json",
            "text": "{vars.report_json}"}}
```

```json
{"act": "store_get_text",
 "params": {"provider": "gdrive", "file_id": "…"}}
```

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/storage-connect/tests -q
```

## Notes

- Google Drive media upload (`uploadType=media`) creates/overwrites by
  name in `folder_id`; for rich metadata (starred, appProperties) use
  the Drive API directly through your own tooling.
- Dropbox download returns the raw content with metadata only in the
  response headers — this bridge surfaces the content text.
- Tokens expire: keep `oauth-token-manager` fresh on the client side and
  paste a new access token here when the 401s start.
