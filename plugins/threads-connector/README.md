# threads-connector (Threads Connector for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Publishes, replies, reads and moderates on Meta **Threads** through the
**official Threads API** with a **per-account transport switch**:

- `direct` — plain HTTPS to `graph.threads.net` from AIA itself. Threads is
  Meta Graph family and EVERY endpoint lives on that one host (token
  exchange, container publishing, reads, quota) — the connector pins the
  host, so a prompt-injected tree cannot aim your tokens anywhere else.
- `dolphin` — the same operations routed through the account's **Dolphin
  Anty browser profile**: the local bridge sidecar resolves the profile's
  proxy at call time and performs the request THROUGH IT, so the IP
  Threads sees stays the profile's IP. Built for pools of accounts that
  must never share a fingerprint, proxy or cookie jar.

Both transports implement the same contract — connect / execute / disconnect
— so trees never learn which mode is in play. Publishing follows the
**container flow strictly** (create -> poll `FINISHED` -> publish; details
below). Quota honesty: the connector invents NO quota numbers — `th_quota`
reads the **ACTUAL** `/me/threads_publishing_limit` response verbatim into
`{th.quota}`; the only local guard is `th_daily_calls` (default 2400), an
honesty budget with Meta's own throttling surfaced verbatim on top.

Inbound side: Threads webhooks arrive on the kernel's
`/ingest/threads-connector` door, are verified **fail-closed** against the
account's `app_secret` (`X-Hub-Signature-256`), parsed into a canonical
**AgentEvent** schema (unknown payloads become `type: "unknown"` without
crashing anything) and can trigger REAL kernel tasks per event type.

![threads-connector — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/threads-connector.png)

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `graph.threads.net` | the ONLY Threads API host (all endpoints) |
| `network` | `127.0.0.1`, `localhost` | the local bridge sidecar (dolphin mode) |
| `secrets` | `th_accounts_json` | the whole account pool, Fernet-encrypted at rest |
| `secrets` | `th_tasks_json` | optional per-event tree map (webhook -> task) |
| `secrets` | `th_bridge_token` | shared secret for the bridge (dolphin mode) |
| `fs` | yes | journal, budgets, dedupe, token cache under `data/plugins/threads-connector/` |
| `ingest` | yes | receives Threads webhook deliveries (Plugin API 1.4) |
| `tasks` | yes | webhook events can submit REAL kernel tasks |

No proxy passwords are ever stored here: in dolphin mode they live in the
Dolphin Anty profile config and are resolved by the bridge at call time.

## Quick start — direct mode (one trusted account)

1. **Meta App**: developers.facebook.com -> Create App, add the **Threads**
   use case / product. Note the **App Secret** (App settings -> Basic).
2. **Authorize**: run the Threads OAuth flow for your account; it returns a
   **short-lived access token** (it lives about an hour).
3. **Exchange it**: `GET
   https://graph.threads.net/v1.0/access_token?grant_type=th_exchange_token&client_secret=<APP_SECRET>&access_token=<SHORT_LIVED>`
   -> a **long-lived token (~60 days)**.
4. Fill `th_accounts_json` (shape below) with that long-lived token and the
   app secret, press Save. The connector keeps the token alive from then
   on — see the token lifecycle section.

## The account pool — `th_accounts_json` secret

```json
{
  "main": {
    "connection_mode": "direct",
    "access_token": "IGQVJ…long-lived Threads token…",
    "app_secret": "abc123def456…",
    "threads_user_id": "1234567890",
    "profile_id": ""
  },
  "pool-1": {
    "connection_mode": "dolphin", "access_token": "IGQVJ…",
    "app_secret": "abc123def456…", "threads_user_id": "1234567891",
    "profile_id": "42"
  }
}
```

| Field | Meaning |
|---|---|
| `connection_mode` | `direct` or `dolphin` (per account — the pool can mix modes) |
| `access_token` | a long-lived token (~60 days via `th_refresh_token`); Fernet-encrypted, scrubbed from every log |
| `app_secret` | the Meta app secret — used for the short->long token exchange and to verify webhook signatures (fail-closed: no secret configured = deliveries refused) |
| `threads_user_id` | the numeric Threads user id — matches webhook entries for attribution (optional but recommended) |
| `profile_id` | Dolphin Anty profile id — REQUIRED for dolphin mode (see the `dolphin-connector` plugin, namespace `threads`) |

The first account in the JSON is the default when an action omits `account`.

## Token lifecycle (short -> long-lived, refreshed before expiry)

- The OAuth flow hands you a **short-lived** token. `th_refresh_token` with
  `mode: "exchange"` turns it long-lived (`grant_type=th_exchange_token`,
  needs `app_secret` on the account entry).
- The connector **refreshes proactively**: a cached long-lived token inside
  the 3-day expiry margin triggers one quiet refresh
  (`grant_type=th_refresh_token`) and the fresh token lands in the fs-jail
  cache — a patrol tree never dies of an expired token. One forced
  refresh+retry also runs automatically when Meta answers 401 /
  invalid-token; a total failure surfaces as `TOKEN_REFRESH_FAILED` with
  Meta's error verbatim.
- `th_refresh_token` (`mode`: `auto` (default) / `refresh` / `exchange`)
  caches the result and reports `token_expires_at=YYYY-MM-DDTHH:MM:SSZ`.
  Pool status (`th_accounts`) embeds the same marker per account
  (`token_expires_at=…` or `token_expires_at=unknown`) — connector-guard
  1.1 parses it for expiry-horizon alerts.
- Honest note: Meta only refreshes tokens at least ~24 h old; younger ones
  are refused (or echoed unchanged) — the connector surfaces that verbatim.

## The strict container flow

`th_publish` / `th_reply` always run create -> poll -> publish:

1. `POST /me/threads` builds the container (carousel children get their own
   containers with `is_carousel_item=true` first).
2. The connector polls `GET /{container-id}?fields=status_code,error_message`
   every `th_container_poll_seconds` (default 10) until `FINISHED`.
3. `POST /me/threads_publish` with `threads_id` publishes the finished
   container and returns the post id (permalink fetched best-effort).

Structured refusals a tree can branch on: `CONTAINER_NOT_FINISHED` (9007
twin), `CONTAINER_TIMEOUT` (`th_container_timeout_seconds`, default 300),
`CONTAINER_FAILED` (Meta rejected the media, message verbatim),
`CONTAINER_EXPIRED`, `PUBLISH_LIMIT_WINDOW` (Meta refused the publish on a
rolling window — read `th_quota` for the ACTUAL numbers).

## Actions

| Action | Params | Result |
|---|---|---|
| `th_publish` | `text?` or `image_url?` or `video_url?` or `carousel_children?` (JSON list of 2-10 public URLs; `.mp4/.mov/.webm` children become VIDEO containers, the rest IMAGE), `account?` | strict container flow; `{th.post}` = `{post_id, container_id, media_type, permalink, timestamp, username, account}`; `{text}` carries the run draft |
| `th_reply` | `reply_to` (target thread id), `text`, `account?` | a TEXT container aimed at the target (the API's `reply_to_id` field), same strict flow; `{th.reply}` |
| `th_read_profile` | `account?` | `{th.profile}` (`id`, `username`, `threads_profile_picture_url`, `threads_biography`) |
| `th_read_threads` | `fields?`, `limit?`, `account?` | `{th.threads}` — the account's published posts (`/me/threads`) |
| `th_read_replies` | `fields?`, `limit?`, `reverse?`, `account?` | `{th.replies}` — the account's replies (`/me/replies`) |
| `th_read_conversation` | `media_id`, `fields?`, `limit?`, `account?` | `{th.conversation}` — the conversation under one post (`/{media-id}/conversation`) |
| `th_hide` | `reply_id`, `hide?=true`, `account?` | hide/unhide a reply (`POST /{reply-id}/manage`) |
| `th_quota` | `fields?`, `account?` | `{th.quota}` — the ACTUAL `/me/threads_publishing_limit` response, keys echoed verbatim (no hardcoded claims) |
| `th_refresh_token` | `mode?=auto/refresh/exchange`, `account?` | refresh before expiry or short->long exchange; `{th.token}` with `token_expires_at` |
| `th_accounts` | — | pool status: mode, flags, bridge health, direct-limit state, `token_expires_at` marker; tokens NEVER shown |
| `th_events_tail` | `n?` | recent canonical webhook events from the journal |

## Events

| Event | Meaning |
|---|---|
| `custom.threads.post` | a publish or reply landed (post id, media type, account) |
| `custom.threads.event` | accepted webhook delivery parsed into canonical events |
| `custom.threads.webhook.rejected_no_secret` | delivery refused: no `app_secret` configured (fail-closed) |
| `custom.threads.webhook.rejected_bad_hmac` | delivery refused: bad or missing `X-Hub-Signature-256` |
| `custom.threads.refused` | any structured refusal (direct-mode limit, container failures, budget, token refresh) |

Canonical AgentEvent types from webhooks: `post.created`, `reply.created`,
`mention.created`, and `unknown` (journaled with a raw excerpt, never fatal).

## Webhooks — fail-closed by design

1. The kernel ingest door is POST-only, but Meta verifies a callback URL
   with a one-time **GET** `hub.challenge` handshake — the bridge answers
   it (env vars in the dolphin-mode section below).
2. Meta App dashboard -> Threads -> Webhooks -> callback URL
   `https://<bridge-host>/webhook/threads`, verify token =
   `TARELGO_BRIDGE_VERIFY_TOKEN`; subscribe to the fields your app has
   access to.
3. Every forwarded delivery must carry a valid `X-Hub-Signature-256`
   (sha256 HMAC of the raw body with an account's `app_secret`):
   **no secret configured** -> refused (`rejected_no_secret`); **bad or
   missing signature** -> refused (`rejected_bad_hmac`). Both are audited;
   Meta retries refused deliveries, so a transient outage never eats an
   event silently. Accepted deliveries are deduped by body hash (1 h
   window) and capped by `th_webhook_max_per_hour` (default 60).

Per-event task routing lives in the `th_tasks_json` secret:

```json
{
  "reply.created": {
    "agent_id": 3,
    "task_name": "Threads reply patrol",
    "tree": {"act": "log_event", "params": {"message":
      "Threads reply from {{event_actor}}: {{event_text}} ({{event_target}})"}}
  }
}
```

Placeholders: `{{event_json}}`, `{{event_type}}`, `{{event_text}}`,
`{{event_actor}}`, `{{event_target}}`, `{{account_id}}`; a `"*"` key
matches every type. Agent id falls back to `th_webhook_agent_id`.

## Dolphin mode and the bridge sidecar

1. Install and enable the **`dolphin-connector`** plugin; make sure the
   Dolphin Anty desktop app is running and authorized on the machine
   (automation needs a paid Anty plan — Starter or higher).
2. For every Threads account either create a Dolphin profile and put its
   id into `profile_id`, or let `dolphin_ensure_account_profile` with
   `namespace: "threads"` do the 1:1 binding for you.
3. Start the **bridge sidecar** on the machine that hosts Dolphin Anty:

   ```bash
   cd plugins/threads-connector/bridge
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_TOKEN=<random shared secret> \
   TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
     python main.py serve --host 127.0.0.1 --port 8083
   ```

   The plugin talks to it at loopback (`th_bridge_url` config, default
   `http://127.0.0.1:8083`); put the same shared secret into the
   `th_bridge_token` secret. If AIA and Dolphin Anty live on different
   machines, tunnel the bridge to the AIA host's loopback (e.g.
   `ssh -L 8083:127.0.0.1:8083 dolphin-host`) — the plugin only ever calls
   loopback, by design.

For webhooks also set `TARELGO_BRIDGE_VERIFY_TOKEN` (the hub.verify_token
Meta echoes) and `TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/threads-connector?key=<key>`
on the bridge. It performs proxy-aware `graph.threads.net` calls (the ONLY
upstream host), answers the `hub.challenge` GET handshake, forwards POSTs
with the signature header intact, and offers CDP page jobs (`POST /page`)
with a threads.net-only origin allowlist.

## Trail examples

```json
{"act": "th_publish", "params": {"account": "main",
        "text": "New drop: {text}"}}
```

```json
{"act": "th_read_conversation", "params": {"media_id": "{th.post.post_id}"}}
```

```json
{"act": "wait_approval", "params": {"prompt": "Post this to Threads?",
         "via": "telegram"}}
```

> **Tip (HITL):** Threads posts are public forever once published — put
> `wait_approval` right before `th_publish` and let a human verdict be
> the publish gate.

## Rate limits, honesty, security

- **Local guard before the platform's own:** `th_daily_calls` (default
  2400) counts every connector-issued Graph call per account per 24h and
  refuses with `RATE_BUDGET_EXCEEDED` when spent. Meta documents a 24h
  rolling API-call and publish window per app+account — tune the number to
  YOUR app's actual figures in the developer portal; the connector also
  surfaces Meta's own throttling verbatim.
- **Writes never auto-retry on throttles.** A throttled publish refuses
  loudly with `THROTTLED_WRITE_REFUSED` — a blind publish retry could
  double-post, and the connector never risks that. Reads back off
  exponentially (1 -> 2 -> 4 -> 8 s) on Graph throttle codes.
- `th_quota` echoes the live `/me/threads_publishing_limit` response
  verbatim — no invented numbers anywhere in the connector.
- Every refusal is a structured SCREAMING_SNAKE code a tree can branch on:
  `BAD_CONFIG`, `DIRECT_MODE_LIMIT`, `RATE_BUDGET_EXCEEDED`,
  `CONTAINER_NOT_FINISHED`, `CONTAINER_TIMEOUT`, `CONTAINER_FAILED`,
  `CONTAINER_EXPIRED`, `PUBLISH_LIMIT_WINDOW`, `TOKEN_REFRESH_FAILED`,
  `THROTTLED_WRITE_REFUSED`, `DOLPHIN_UNAVAILABLE` (+ start hint) — all
  scrubbed of tokens and secrets first.
- Tokens and app secrets live only in the Fernet store + the fs-jailed
  refresh cache; `_scrub()` runs on every error path; `th_accounts` shows
  flags and expiry timestamps, never values.
- The bridge keeps proxy credentials inside the Dolphin profile config and
  its own process; nothing proxy-related is ever journalled. State-changing
  ops (publish, reply, hide, token refresh, webhook task triggers) append
  one JSONL line stamped `tarelgo:threads-connector:v1` to `audit.jsonl`
  in the fs jail.

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector` (`1.4.0-igtkreels`)
- Wave 3 — `connector-scheduler`, `connector-guard` (`1.5.0-guardsched`)
- Wave 4 — `youtube-connector`, `threads-connector` (this plugin), `x-connector`,
  `pinterest-connector`, `linkedin-connector`, `media-asset-hub`,
  `account-warming` + connector-guard / connector-scheduler 1.1.0 (`v1.6.0-wave4`)
