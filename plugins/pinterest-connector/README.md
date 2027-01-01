# pinterest-connector (Pinterest Connector for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Creates, reads and deletes **pins and boards** through the **official
Pinterest v5 API** with a **per-account transport switch**:

- `direct` — plain HTTPS to `api.pinterest.com` from AIA itself. Minimal
  overhead, zero local components; the OAuth token rides the
  Authorization header only.
- `dolphin` — the same operations routed through the account's
  **Dolphin Anty browser profile**: the local bridge sidecar resolves
  the profile's proxy at call time and performs the request THROUGH IT,
  so the IP Pinterest sees stays the profile's IP. Built for pools that
  must never share a fingerprint, proxy or cookie jar. The bridge also
  carries the **binary image POST** the kernel transport cannot.

Both transports implement the same contract — connect / execute /
disconnect — so trees and run variables never learn which mode is in
play. Switching a single account is one JSON field in the account pool.

Honesty first: Pinterest has **no general webhook service**, so this
plugin declares **no ingest permission** and ships no webhook parser —
there is nothing inbound to pretend about.

![pinterest-connector — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/pinterest-connector.png)

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `api.pinterest.com` | the only Pinterest host: OAuth token endpoint + every v5 REST call |
| `network` | `127.0.0.1`, `localhost` | the local bridge sidecar (dolphin mode) |
| `secrets` | `pin_accounts_json` | the whole account pool, Fernet-encrypted at rest |
| `secrets` | `pin_bridge_token` | shared secret for the bridge (dolphin mode) |
| `fs` | yes | event journal, budgets, token cache, audit trail under `data/plugins/pinterest-connector/` |
| `ingest` | **no** | Pinterest has no general webhooks — honest refusal to pretend |
| `tasks` | **no** | nothing inbound to trigger tasks on |

No proxy passwords are stored here: in dolphin mode they live in the
Dolphin Anty profile config and are resolved by the bridge at call time.

## The account pool — `pin_accounts_json` secret

```json
{
  "main": {
    "connection_mode": "direct",
    "access_token": "pina~long-lived access token~",
    "refresh_token": "pinr~refresh token~",
    "client_id": "1234567890",
    "client_secret": "9876543210abcdef",
    "user_id": "9876543210",
    "profile_id": ""
  },
  "pool-1": {
    "connection_mode": "dolphin",
    "access_token": "pina~",
    "refresh_token": "pinr~",
    "user_id": "",
    "profile_id": "42"
  }
}
```

| Field | Meaning |
|---|---|
| `connection_mode` | `direct` or `dolphin` (per account — the pool can mix modes) |
| `access_token` | the OAuth access token; Fernet-encrypted, scrubbed from every log |
| `refresh_token` | the OAuth refresh token — powers the automatic refresh ladder |
| `client_id` / `client_secret` | the Pinterest app credentials — Basic-auth parts of the refresh grant |
| `user_id` | the Pinterest account id (optional; handy for audit trails) |
| `profile_id` | Dolphin Anty profile id — REQUIRED for dolphin mode (see the `dolphin-connector` plugin, namespace `pinterest`) |

The first account in the JSON is the default when an action omits `account`.

## Token lifecycle (automatic refresh ladder)

Pinterest access tokens are long-lived and every refresh grant answers
with an explicit `expires_in`. The connector
(1) caches the freshest token + its absolute expiry in the fs jail
(state.db, SQLite WAL); (2) refreshes **automatically** inside the
safety margin (1 h before expiry) via the `refresh_token` grant at
`POST /v5/oauth/token` with **Basic auth** of `client_id:client_secret`;
(3) on a `401` performs **ONE forced refresh + retry** (a write is
never retried blindly after a failed refresh); (4) tracks
`token_expires_at` per account — the pool card embeds the exact marker
`token_expires_at=YYYY-MM-DDTHH:MM:SSZ` (or `unknown`) which
**connector-guard 1.1** parses into expiry-horizon alerts; (5)
`pin_refresh_token` forces a refresh on demand. The cache holds the
newest values only; the secret stays the fallback.

## Quick start — direct mode (one trusted account)

1. Create the app at developers.pinterest.com -> My apps. Note the
   **app id** and **app secret**.
2. Authorize with scopes matching what the trees will do (at minimum
   `boards:read`, `boards:write`, `pins:read`, `pins:write`,
   `user_account:read`, plus the analytics scopes for `pin_analytics`),
   exchange the code for a token and KEEP the `refresh_token`.
3. Fill `pin_accounts_json` (`connection_mode: "direct"`, token +
   refresh token + client credentials), press Save. Pinterest requires
   app review before accounts OTHER than the app owner's can use it.

## Dolphin mode (pools) + the bridge sidecar

1. Install and enable the **`dolphin-connector`** plugin; the Dolphin
   Anty desktop app must run and be authorized on that machine
   (automation needs a paid Anty plan — Starter or higher).
2. For every Pinterest account either create a Dolphin profile and put
   its id into `profile_id`, or let `dolphin_ensure_account_profile`
   with `namespace: "pinterest"` do the 1:1 binding for you.
3. Start the **bridge sidecar** on the machine that hosts Dolphin Anty:

   ```bash
   cd plugins/pinterest-connector/bridge
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_TOKEN=<random shared secret> \
   TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
     python bridge/main.py serve --host 127.0.0.1 --port 8085
   ```

   The plugin talks to it at loopback (`pin_bridge_url` config, default
   `http://127.0.0.1:8085`); put the same shared secret into the
   `pin_bridge_token` secret. If AIA and Dolphin Anty live on different
   machines, tunnel the bridge to the AIA host's loopback (e.g.
   `ssh -L 8085:127.0.0.1:8085 dolphin-host`) — the plugin only ever
   calls loopback, by design.

The bridge exposes exactly three jobs: proxy-aware `api.pinterest.com`
calls (`POST /api`), the binary image POST (`POST /pin_image`), and CDP
page jobs with a pinterest.com-only origin allowlist (`POST /page`).
Every route checks `X-Bridge-Token`; proxy passwords never leave the
bridge process.

## Image sources — honest routing

`pin_create` takes exactly ONE image source:

- `image_url` — a **publicly reachable URL**; Pinterest pulls it
  (`media_source: image_url`). Works in BOTH modes.
- `image_path` / `image_base64` — a file **inside the fs jail** or
  inline base64 (10 MB cap); the connector encodes it and, in dolphin
  mode, POSTs it through the bridge as `media_source: image_base64`.

The binary route needs the bridge (the kernel transport carries text
only). In **direct** mode `image_path` / `image_base64` refuse with
`IMAGE_SOURCE_REQUIRES_BRIDGE` + the exact bridge start command — the
refusal names the fix, not just the problem.

## Actions

| Action | Params | Result |
|---|---|---|
| `pin_create` | `board_id`, `image_url` OR `image_path`/`image_base64`, `title?`, `description?`, `link?`, `account?` | guarded, audited; `{pin.post}` = `{pin_id, board_id, account, media_source, link, created_at}`; emits `custom.pinterest.post` |
| `pin_delete` | `pin_id`, `account?` | guarded, audited |
| `pin_read` | `pin_id`, `fields?`, `account?` | `{pin.pin}` |
| `pin_board_create` | `name`, `description?`, `privacy?` (public/protected/secret), `account?` | guarded, audited; `{pin.board}` |
| `pin_board_list` | `page_size?≤100`, `bookmark?`, `fields?`, `account?` | `{pin.boards}` + next bookmark |
| `pin_board_pins` | `board_id`, `page_size?≤100`, `bookmark?`, `fields?`, `account?` | `{pin.board_pins}` + next bookmark |
| `pin_analytics` | `pin_id`, `metric_types?`, `start_date?`/`end_date?` or `days?≤90`, `app_types?`, `split_field?`, `account?` | `{pin.analytics}`; a 403 surfaces `ACCESS_DENIED` verbatim — no fake zeros |
| `pin_account_read` | `fields?`, `account?` | `{pin.profile}` — /v5/user_account (username, followers, pin count, monthly views) |
| `pin_refresh_token` | `account?` | forces the refresh grant now; caches token + expiry in the fs jail |
| `pin_accounts` | — | pool status: mode, token/refresh flags, client id, `token_expires_at` marker, bridge health, direct-limit state; tokens NEVER shown |

## Events

| Event | When |
|---|---|
| `custom.pinterest.post` | a pin was created (account, pin_id, board_id, media_source) |
| `custom.pinterest.refused` | a fail-closed refusal fired (`DIRECT_MODE_LIMIT`, `IMAGE_SOURCE_REQUIRES_BRIDGE`, ...) |

No webhook events exist — Pinterest has no general webhooks (see Permissions).

## Trail examples

```json
{"act": "pin_create", "params": {"account": "main",
        "board_id": "1119591000000000000",
        "image_path": "assets/autumn-drop.jpg",
        "title": "Autumn drop is live: {text}",
        "link": "https://shop.example.io/autumn"}}
```

```json
{"act": "pin_analytics", "params": {"pin_id": "{pin.post.pin_id}",
        "days": 30}}
```

> **Tip (HITL):** a pin is public instantly — put `wait_approval` right
> before `pin_create` in trails that post on behalf of humans.

## Rate limits, honesty, security

Pinterest meters per app, per token and per endpoint, so no official
numeric ceiling exists to quote. The guards are CONFIGURABLE, not
invented:

- `pin_per_hour` (default 30) and `pin_daily` (default 300) count
  state-changing calls (pin create/delete, board create) per account,
  tips say "tune to your app's limits in the developer portal".
  Exhausted -> `RATE_BUDGET_EXCEEDED`; Pinterest's own 429 surfaces
  verbatim on top of the local guard.
- READS back off exponentially (1->2->4->8 s) on 429; a **write**
  refuses loudly on the first hit — a blind pin retry would double-pin.
- Every refusal is a structured code a tree can branch on:
  `BAD_CONFIG`, `DIRECT_MODE_LIMIT`, `IMAGE_SOURCE_REQUIRES_BRIDGE`,
  `RATE_BUDGET_EXCEEDED`, `ACCESS_DENIED`, `DOLPHIN_UNAVAILABLE` — all
  scrubbed of tokens and secrets first. Every state-changing op
  appends one JSONL line to `audit.jsonl` stamped
  `tarelgo:pinterest-connector:v1` (append-only).
- The bridge keeps proxy credentials inside the Dolphin profile config
  and its own process; the API host is FIXED to `api.pinterest.com` in
  BOTH the plugin and the bridge. Tokens and the client secret live
  only in the Fernet store + the fs-jailed refresh cache; `_scrub()`
  runs on every error path; `pin_accounts` shows flags and the
  `token_expires_at` marker, never values.

## Honest limits

- Analytics need the app to carry the analytics scopes AND the account
  to grant them; without them Pinterest answers 403 and the connector
  surfaces `ACCESS_DENIED` with the server text — no fake zeros.
- CDP page jobs are a generic primitive with a pinterest.com-only
  origin allowlist; UI scraping recipes change with every Pinterest
  redesign and are deliberately not hardcoded here.
- The binary image route caps at 10 MB and the media types the API
  accepts; Pinterest validates the media and the connector surfaces
  its answer verbatim.

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector`,
  `dolphin-connector` 1.1.0 (`1.4.0-igtkreels`)
- Wave 3 — `connector-scheduler` and `connector-guard` — the pacing
  ladder and the fleet watchdog (`1.5.0-guardsched`)
- Wave 4 — `youtube-connector`, `threads-connector`, `x-connector`,
  `pinterest-connector` (this plugin), `linkedin-connector`,
  `media-asset-hub`, `account-warming` (`1.6.0-wave4`)
