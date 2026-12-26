# backup-connect — S3-compatible backup targets behind one bridge

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). The
backup-tools category: every major S3-compatible object store behind one
uniform bridge, signed with **AWS Signature v4 implemented on the
standard library only** — no vendor SDK, no CLI, no extra dependencies.

## Targets

| Target | Endpoint | Secrets (Plugins page) | Config |
|---|---|---|---|
| Amazon S3 | `https://s3.amazonaws.com` (path-style) | `aws_access_key`, `aws_secret_key` | `region_aws` |
| Backblaze B2 | `s3.<region>.backblazeb2.com` | `backblaze_key_id`, `backblaze_app_key` | `endpoint_backblaze`, `region_backblaze` |
| Wasabi | `s3.wasabisys.com` | `wasabi_access_key`, `wasabi_secret_key` | `endpoint_wasabi`, `region_wasabi` |
| Custom | your https root (MinIO, Cloudflare R2, gateways) | `custom_access_key`, `custom_secret_key` | `endpoint_custom` (**required**), `region_custom` |

The custom endpoint is admin-provisioned and https-validated (scheme,
hostname regex, no embedded credentials, no path) — the same precedent
as the CRM instance URLs.

## Actions

| Action | Params | What it does |
|---|---|---|
| `bk_targets` | — | catalog + secret pair per target |
| `bk_test` | `target`, `bucket` | signed `HEAD /bucket` |
| `bk_put` | `target`, `bucket`, `data` (dict or str), `key?`, `name?`, `content_type?` | upload one snapshot; without `key` it is auto-dated `backups/YYYY-MM-DD/<name>-HHMMSS.json`; the key lands in `vars["backup"]["key"]` |
| `bk_list` | `target`, `bucket`, `prefix?` (default `backups/`), `max_keys?` (≤ 100) | `GET ?list-type=2` — object list lands in `vars["backup"]["objects"]` |
| `bk_get` | `target`, `bucket`, `key` | download as text/JSON → `vars["backup"]["text"]` / `["json"]` |

**No delete action — by design.** A backup bridge must not be able to
destroy backups; purge/rotation stays with the vendor's lifecycle rules
or your console.

## Security posture

- https only everywhere (fixed hosts for the named vendors, validated
  admin URL for custom), no redirects followed, 25 s timeout;
- AWS SigV4 headers variant, `x-amz-content-sha256` payload digest,
  scope-pinned signing key chain — the implementation is pinned to the
  published AWS General Reference test vector in the offline suite;
- payload cap for uploads (`max_payload_kb`, default 100 KB, clamp
  1..1024), 20 KB answer cap, bucket-name regex, object-key allowlist
  (`..` refused), XML listing parsed only after an ENTITY-declaration
  gate;
- refusals (unknown target, missing secrets, non-https endpoint, bad
  bucket/key, oversized payload, hostile XML) emit
  `custom.backup.refused`.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `s3.amazonaws.com`, `s3.us-west-004.backblazeb2.com`, `s3.wasabisys.com` | the fixed vendor endpoints (custom rides the validated secret URL) |
| `secrets` | one access/secret pair per target | credentials per target |
| `fs` | false | no local files — the plugin is a pure bridge |
| `approvals` / `tasks` / `pride` / `ingest` | false | outbound bridge only |

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/backup-connect/tests -q
```

## Notes

- Text/JSON snapshots only (`bk_put` refuses non-text payloads): run
  reports, exports, config states, chat logs. Bigger transfers belong to
  `storage-connect` (Drive/Dropbox/OneDrive) or `files-io` (local).
- Path-style addressing (`endpoint/bucket/key`) works on AWS (us-east-1
  global endpoint), B2, Wasabi, MinIO and R2; if your AWS bucket lives
  in another region, set `region_aws` to it — the signature scope
  follows the config.
- IAM/B2/Wasabi keys must allow `s3:PutObject` / `s3:GetObject` /
  `s3:ListBucket` on the target bucket; `bk_test` only needs
  `s3:ListBucket` (a signed HEAD).
