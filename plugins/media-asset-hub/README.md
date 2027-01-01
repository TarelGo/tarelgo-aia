# media-asset-hub (The Signed-URL Seam for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

The store that sits **between your files and the connectors' URL-based media
uploads**. Every connector in the pack takes a public `image_url` /
`media_url` when it publishes: `ig_publish` pulls the image, `pin_create`
pulls it (PULL), `li_post` attaches a picture URL, YouTube thumbnails and
Threads carousels are the same. The platform's fetcher needs a link it can
GET — and you need that link to be **public, expiring, and honest**.

This plugin closes that gap in three moves:

1. **`mh_register`** lands the bytes in a content-addressed store inside the
   fs jail: `blobs/<sha256>.<ext>` + a SQLite index (`assets.db`, WAL).
   Identical content dedupes onto one record (`use_count` goes up, the store
   does not grow).
2. **`mh_sign`** mints an expiring public URL:
   `{mh.url} = {mh_public_base}/{asset_id}/{token}/{exp}/{filename}` —
   the token is `urlsafe HMAC-SHA256(mh_serve_secret, "{asset_id}:{exp}")`.
3. **serve.py** — a dependency-free stdlib sidecar behind your nginx —
   verifies the token (same formula, fail-closed) and serves the exact
   registered bytes until `exp`. Everything else is refused.

No bridge, no Dolphin, no network permission: the plugin never fetches
anything, and the sidecar only ever serves what the store already holds.

![media-asset-hub — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/media-asset-hub.png)

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — | no sockets of its own: registering is local, serving is the sidecar's job |
| `secrets` | `mh_serve_secret` | the HMAC key for signing; serve.py must get the SAME value via `TARELGO_MH_SECRET` |
| `fs` | yes | `assets.db` (SQLite, WAL), `blobs/<sha256>.<ext>`, `audit.jsonl`, `serve-access.log` under `data/plugins/media-asset-hub/` |
| `ingest` | — | no webhooks: nothing to receive |
| `tasks` | — | no kernel tasks: store work is direct and fast |
| `approvals` | — | no HITL doors: publishing decisions live in the connectors |

`on_failure: fail-closed`: signing without the secret, serving without the
jail env, registering past the store cap — all refuse loudly instead of
producing something broken or half-true.

## Quick start (10 minutes)

1. Copy the folder into `AIA_PLUGINS_DIR`, Admin panel → Plugins →
   **Rescan** → **Enable** `media-asset-hub`.
2. Set the plugin secret `mh_serve_secret` (a long random string) and the
   config `mh_public_base` (see the nginx block below — usually
   `https://<your-host>/media`).
3. Start the sidecar on the host that runs nginx, with the SAME secret and
   the plugin's data dir:
   ```bash
   export TARELGO_MH_SECRET="<the same value as the plugin's mh_serve_secret>"
   export TARELGO_MH_JAIL="<AIA data dir>/plugins/media-asset-hub"
   python3 serve.py serve --host 127.0.0.1 --port 8087
   ```
   `curl 127.0.0.1:8087/health` must answer `ok` on the box itself.
4. Tell nginx to forward the public prefix (strip it with the trailing slash):
   ```nginx
   location /media/ {
       proxy_pass http://127.0.0.1:8087/;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_read_timeout 60s;
   }
   ```
   Now `https://<your-host>/media/...` reaches serve.py, and the outside
   world never sees the port.
5. Register, sign, publish — from any trail:
   ```json
   {"act": "mh_register", "params": {"name": "launch-hero", "kind": "image",
           "source": "base64", "b64": "{image_b64}", "tags": ["launch"]}}
   {"act": "mh_sign", "params": {"name": "launch-hero", "ttl_minutes": 60}}
   {"act": "ig_publish", "params": {"account": "main", "media_type": "photo",
           "image_url": "{mh.url}", "caption": "It is out"}}
   ```
   `{mh.url}` is valid until its `exp`; re-sign any time — signing is cheap
   and local, no upload happens twice.

## The three register modes (the honesty table)

| Mode | What is stored | sha256 | verified | Servable via mh_sign | Notes |
|---|---|---|---|---|---|
| `path` | the file's bytes, copied into `blobs/` | yes — content-addressed | yes | yes | the path MUST resolve inside the fs jail; `..`, symlinks out, absolute paths outside — refused (`MH_PATH_REFUSED`) |
| `base64` | the decoded bytes (cap 8 MB), written into `blobs/` | yes — content-addressed | yes | yes | `data:` URLs tolerated; magic bytes sniff the extension/mime when you do not pass them |
| `url_ref` | the URL string, verbatim | **empty** | **false** | **no** (`MH_URL_REF_NOT_SERVABLE`) | pointer-only: NO network permission, never fetched, never vouched for; the connector fetches the URL itself |

path/base64 are **content-addressed**: the blob filename IS the sha256, the
asset_id IS the sha256, and re-registering identical bytes bumps `use_count`
on the existing record instead of duplicating anything. url_ref records get
a `ref...` id and a fingerprint of the URL for dedupe — that fingerprint is
NOT a content hash and the README will not pretend it is.

## Actions

| Action | Params | What it does |
|---|---|---|
| `mh_register` | `name`, `kind` (image\|video\|audio\|doc), `source` (path\|base64\|url_ref), `path?`/`b64?`/`url?`, `mime?`, `tags?` | store bytes content-addressed or record a pointer; refuses past the store cap; puts the record into `{mh}` vars |
| `mh_sign` | `asset_id` or `name`, `ttl_minutes?` (default `mh_sign_ttl_default_minutes` = 60, max 7 days) | mint the expiring URL into `{mh.url}`; fails closed without `mh_serve_secret` or `mh_public_base`; pointer records and missing blobs refuse |
| `mh_list` | `kind?`, `tag?`, `limit?` (default 20, max 200) | asset records into `{mh.assets}`, newest first — no tokens, no secret material |
| `mh_get` | `asset_id` or `name` | one record into `{mh.asset}` |
| `mh_tag` | `asset_id` or `name`, `add?`, `remove?` | update the tag set (lowercase `[a-z0-9._-]`, max 12) that `mh_list` filters on |
| `mh_forget` | `asset_id` or `name` | remove the record AND its blob; signed URLs in the wild die with it (serve.py answers 404) |
| `mh_gc` | — | age sweep: blobs no live signed URL references and older than `mh_gc_days` (default 30) go away, record + file; cap sweep: over `mh_max_store_mb` (default 512) the oldest unreferenced blobs go first; referenced assets are never touched; always audited |
| `mh_stats` | — | counters into `{mh.stats}`: by kind, pointers vs content-backed, live signed, gc-eligible, store bytes vs cap |

## The signed URL, anatomized

```
https://<your-host>/media/<asset_id>/<token>/<exp>/<filename>
                              │          │      │      │
        64-hex sha256 ────────┘          │      │      └── slug.ext, must match the record
        urlsafe HMAC-SHA256 ─────────────┘      └── epoch seconds, expires here
        (secret, "{asset_id}:{exp}")
```

- The token is **43 characters of base64url, no padding** — one URL segment,
  no quoting. serve.py recomputes it and compares in constant time.
- Expired? `403 TOKEN_EXPIRED`. Foreign secret or tampered? `403
  TOKEN_INVALID`. Wrong filename for a valid token? `404` — the server
  confirms nothing about the store before the token checks out.
- Keep TTLs short. A leaked URL is worthless within the hour; re-signing is
  free. `mh_sign` caps the TTL at 7 days, serve.py refuses `exp` more than
  30 days ahead — belt and suspenders.

## Events

| Event | When |
|---|---|
| `custom.mediahub.registered` | an asset entered the store (deduped registrations carry `deduped: true`) |
| `custom.mediahub.forgotten` | a record + blob were removed |
| `custom.mediahub.gc` | a gc run finished (counts, freed bytes, store size) |

Every state change also lands in `audit.jsonl` stamped
`tarelgo:media-asset-hub:v1` — register, sign (ids and `exp` only, never the
token), tag, forget, gc, plugin errors. Signing and tagging are audited but
deliberately NOT on the event bus: the manifest declares exactly what the
plugin emits.

## The intended Trail (a PULL publish without leaking your disk)

```json
{"act": "files-io", "params": {"op": "read", "path": "drops/hero.png"}}
{"act": "mh_register", "params": {"name": "hero", "kind": "image",
        "source": "base64", "b64": "{file_b64}", "mime": "image/png"}}
{"act": "mh_sign", "params": {"name": "hero", "ttl_minutes": 45}}
{"act": "pin_create", "params": {"board_id": "...",
        "image_url": "{mh.url}", "title": "{text}"}}
```

The platform fetches the signed URL during publish; the URL expires before
your coffee cools. Nothing on your server is listable, nothing is guessable,
and forgetting the asset kills every copy of the link instantly.

## GC and the store cap (retention without cron)

The store self-heals on demand — `mh_gc` is a tree action you can wire into a
Patrol binding, call from a trail, or just run after a campaign:

1. **Age sweep** — a content blob whose last signed URL expired (or that was
   never signed) AND that has not been used for `mh_gc_days` (default 30) is
   deleted, record + file, together with every registration that pointed at
   it. `use_count` is a registration count, not a promise — liveness is the
   signed URL arithmetic (`last_signed + ttl`).
2. **Cap sweep** — while `blobs/` is over `mh_max_store_mb` (default 512),
   the oldest unreferenced blobs go first, regardless of age. Referenced
   assets (a live signed URL) are never touched: a signed URL is a promise,
   and the hub keeps its promises.

`url_ref` pointers have no blobs — they survive both sweeps and are
invisible to the cap (they cost one DB row, not disk). Every gc run lands
in `audit.jsonl` and on `custom.mediahub.gc` with the counts and freed
bytes.

## Tuning tips

- **Set `mh_public_base` before signing.** It is the prefix the world sees;
  `mh_sign` refuses while it is empty rather than minting a URL that 404s.
- **Short TTLs by default.** 60 minutes covers a publish window; re-sign
  for retries. Anything longer should be a conscious decision.
- **One asset per unique content.** Register the same hero image for three
  platforms and you get ONE record, one blob, three signed URLs — the store
  stays tiny and `mh_forget` retracts all of them at once.
- **Tags beat names for fleets.** `mh_list {tag: "q3-launch"}` finds the
  whole drop; `mh_tag {add: "q3-launch"}` groups after the fact.
- **Run `mh_gc` after a campaign**, not on a timer you will forget — the
  cap sweep keeps you safe either way.
- **The sidecar is stateless.** Kill it, restart it, move it — the store is
  the SQLite file plus blobs; the secret is the only shared state.

## Security notes

- **Token model**: `urlsafe HMAC-SHA256(mh_serve_secret, "{asset_id}:{exp}")`
  — verification needs only the secret and the two URL fields, so serve.py
  answers without trusting the URL beyond an exact match. Fail-closed on
  BOTH sides: the plugin refuses to sign without the secret
  (`MH_SIGN_NO_SECRET`), serve.py refuses to start without its env and
  refuses every unsigned / foreign-secret / expired request.
- **Expiry**: `exp` is compared at serve time; `Cache-Control` mirrors the
  remaining life so intermediate caches do not outlive the token.
- **Jail confinement**: blobs live under the plugin data dir; `path` mode
  refuses anything resolving outside it; serve.py builds the blob path from
  the database row (sha256 + ext), never from the URL — a valid token can
  only resolve to the exact registered bytes. No directory listing, no
  traversal, strict charsets on every segment.
- **The secret never appears** in any output, log, audit line, event or
  error — not in the plugin, not in serve.py. The access log elides the
  token segment, so log readers cannot replay URLs.
- **serve.py health** answers on loopback only; bind it to `127.0.0.1` and
  let nginx be the only door from the internet.
- `svg` / `html` / doc responses carry `Content-Security-Policy: sandbox`
  and every response carries `X-Content-Type-Options: nosniff`.
- The store is capped (`mh_max_store_mb`), gc is audited, and the whole
  thing is stdlib-only — plugin.py imports nothing beyond the standard
  library, serve.py likewise. Ships disabled (`default_on: false`).

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector`,
  `dolphin-connector` 1.1.0 (`1.4.0-igtkreels`)
- Wave 3 — `connector-scheduler`, `connector-guard` (`1.5.0-guardsched`)
- Wave 4 — `youtube-connector`, `threads-connector`, `x-connector`,
  `pinterest-connector`, `linkedin-connector`, `account-warming` and
  `media-asset-hub` (this plugin — the shared media seam for all of them)
  (`v1.6.0-wave4`) — you are here.
