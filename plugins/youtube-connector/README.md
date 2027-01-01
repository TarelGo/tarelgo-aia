# youtube-connector (YouTube Connector for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Publishes, reads, comments and moderates on YouTube through the **official
YouTube Data API v3** with a **per-account transport switch**:

- `direct` — plain HTTPS to `www.googleapis.com` (Data API) and
  `oauth2.googleapis.com` (Google OAuth 2.0) from AIA itself. Reads,
  comments, moderation and metrics work here; binary uploads do NOT —
  the kernel transport carries text only, so `yt_publish_video` refuses
  with `VIDEO_UPLOAD_REQUIRES_BRIDGE` and `yt_set_thumbnail` refuses with
  `THUMBNAIL_REQUIRES_BRIDGE` (the exact bridge start command is in the
  refusal text).
- `dolphin` — the same operations routed through the account's
  **Dolphin Anty browser profile**: the local bridge sidecar resolves the
  profile's proxy at call time, performs the request THROUGH IT and
  carries the binary work (resumable video upload, thumbnail bytes) plus
  CDP page jobs over youtube.com — built for pools of channels that must
  never share a fingerprint, proxy or cookie jar.

Both transports implement the same contract — connect / execute /
disconnect — so trees and run variables never learn which mode is in play;
switching a single account is one JSON field in the account pool.

![youtube-connector — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/youtube-connector.png)

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `www.googleapis.com`, `oauth2.googleapis.com` | YouTube Data API v3 (fixed host) + the Google OAuth 2.0 token endpoint |
| `network` | `127.0.0.1`, `localhost` | the local bridge sidecar (dolphin mode + webhook handshake) |
| `secrets` | `yt_accounts_json` | the whole account pool, Fernet-encrypted at rest |
| `secrets` | `yt_tasks_json` | optional per-event tree map (webhook -> task) |
| `secrets` | `yt_bridge_token` | shared secret for the bridge (dolphin mode) |
| `fs` | yes | journal, audit trail, quota ledger, token cache under `data/plugins/youtube-connector/` |
| `ingest` | yes | receives PubSubHubbub ATOM deliveries (Plugin API 1.4) |
| `tasks` | yes | webhook events can submit REAL kernel tasks |

No proxy passwords are ever stored here: in dolphin mode they live in the Dolphin Anty profile config and are resolved by the bridge at call time.

## Quick start (direct mode, one own channel)

1. **Google Cloud project**: console.cloud.google.com -> create a project
   -> enable **YouTube Data API v3**.
2. **OAuth client**: APIs & Services -> Credentials -> *Web application*;
   put the `client_id` and `client_secret` into the pool entry.
3. **Consent flow**: authorize with `access_type=offline` and the scopes
   `https://www.googleapis.com/auth/youtube` (or `youtube.force-ssl` —
   required for moderation) and `youtube.readonly`; Google answers one
   `refresh_token` — paste it into the pool entry.
4. Fill `yt_accounts_json` as below, press Save (first entry = default when
   an action omits `account`). A fresh Google project gets **10000
   units/day** for the Data API — the local ledger defaults to 9500 so you
   never see Google's own refusal first.

## The account pool — `yt_accounts_json` secret

```json
{
  "main": {
    "connection_mode": "direct",
    "access_token": "ya29.…(short-lived; the refresh ladder owns it)",
    "refresh_token": "1//0g…",
    "client_id": "1234567890-abc.apps.googleusercontent.com",
    "client_secret": "GOCSPX-…",
    "channel_id": "UCxxxxxxxxxxxxxxxxxxxxxx",
    "profile_id": ""
  }
}
```

A dolphin-mode entry sets `"connection_mode": "dolphin"` and fills `profile_id`.

| Field | Meaning |
|---|---|
| `connection_mode` | `direct` or `dolphin` (per account — the pool can mix modes) |
| `access_token` | the current access token (~1 h TTL); used until the cache mints a fresher one |
| `refresh_token` | the offline grant from the consent flow — the connector NEVER invents one |
| `client_id` / `client_secret` | the OAuth client — both required for the refresh grant |
| `channel_id` | optional `UC…` — scopes `yt_read_comments` to the whole channel and pins search results |
| `profile_id` | Dolphin Anty profile id — REQUIRED for dolphin mode (see the `dolphin-connector` plugin, namespace `youtube`) |

## OAuth / token lifecycle — the automatic refresh ladder

Google access tokens live **about one hour** — the connector treats that
as a fact, not an error:

1. **Fs-jail cache first.** Every call reads the cached token from
   `data/plugins/youtube-connector/state.db` (SQLite WAL), refreshed
   automatically inside a safety margin before expiry.
2. **One forced refresh + retry on 401.** When YouTube answers
   `401 invalid_credentials` (or `authError`), the connector refreshes
   the token from the account's `refresh_token` at
   `oauth2.googleapis.com/token` and retries the call exactly once — a 401
   request never landed on the platform, so this retry cannot double-post.
3. **`yt_refresh_token` on demand.** Forces the same refresh, caches it
   and reports `token_expires_at` in the exact
   `token_expires_at=YYYY-MM-DDTHH:MM:SSZ` (UTC) format connector-guard 1.1
   parses for expiry-horizon alerts (`token_expires_at=unknown` when no
   cached expiry exists yet).
4. **Refusal when refresh dies.** If Google refuses the refresh grant the
   error is `TOKEN_REFRESH_FAILED` with Google's own words, scrubbed of
   every credential — re-run the consent flow for that account. Tokens and
   refresh tokens are scrubbed from every error, log, journal line and
   summary; `yt_accounts` shows flags, never values.

## The quota ledger (local, honest, project-day)

Google bills the Data API in fixed **units** per project per day (official
ceiling **10000** — documented by Google, so we state it plainly). The
connector keeps its own ledger in the fs jail and refuses BEFORE the call when
a documented cost would cross the budget (`QUOTA_BUDGET_EXCEEDED`, reset at
local midnight); units are recorded only on the ACTUAL response — a locally
refused write never consumes its quota guess.

| Call | Units (Google's published table) |
|---|---|
| `videos.insert` (publish a video) | 1600 |
| `thumbnails.set` (custom thumbnail) | 50 |
| `search.list` (the `query` path of `yt_read_videos`) | 100 |
| `commentThreads.insert` (`yt_post_comment`) | 50 |
| `comments.insert` (`yt_reply_comment`) | 50 |
| `comments.setModerationStatus` (`yt_set_moderation`) | 50 |
| plain list/read calls (`channels.list`, `videos.list`, `playlistItems.list`, `commentThreads.list`) | 1 |

Config: `yt_daily_units` (default 9500). If Google's own refusal arrives
first anyway (`quotaExceeded` / `dailyLimitExceeded`), the connector surfaces
it as `QUOTA_PLATFORM_EXCEEDED` with Google's message — no fake zeros.

## Actions

| Action | Params | Result |
|---|---|---|
| `yt_publish_video` | `video_url`, `title`, `description?`, `tags?` (JSON list or comma string), `category_id?`, `privacy_status?` (public/unlisted/private, default private), `made_for_kids?`, `is_shorts?`, `account?` | bridge-only resumable `videos.insert` (1600 units); `{yt.video}`; direct mode -> `VIDEO_UPLOAD_REQUIRES_BRIDGE` |
| `yt_set_thumbnail` | `video_id`, `image_url` (http(s) — the bridge fetches it), `account?` | bridge-only binary upload, official 2 MB ceiling (50 units); `{yt.thumbnail}`; direct -> `THUMBNAIL_REQUIRES_BRIDGE` |
| `yt_read_channel` | `account?` | `channels.list part=snippet,statistics mine=true` (1 unit); `{yt.channel}` |
| `yt_read_videos` | `query?`, `limit?≤50`, `account?` | without `query`: uploads playlist via `playlistItems.list`; with `query`: `search.list` (100 units); `{yt.videos}` |
| `yt_read_comments` | `video_id?`, `limit?≤100`, `account?` | `commentThreads.list` (1 unit); whole channel when `channel_id` is on the account and `video_id` omitted; `{yt.comments}` |
| `yt_post_comment` | `text`, `video_id?` or `channel_id?`, `account?` | `commentThreads.insert` (50 units); `{yt.comment}` |
| `yt_reply_comment` | `comment_id`, `text`, `account?` | `comments.insert` with `parentId` (50 units); `{yt.reply}` |
| `yt_set_moderation` | `comment_id`, `moderation_status` (`heldForReview`\|`published`\|`rejected`), `ban_author?`, `account?` | `comments.setModerationStatus` (50 units); `{yt.moderation}` |
| `yt_metrics` | `video_id` or `video_ids` (up to 50, comma-separated), `account?` | `videos.list part=statistics` (1 unit); `{yt.metrics}` |
| `yt_refresh_token` | `account?` | forced refresh, fs-jail cache, `token_expires_at` marker |
| `yt_accounts` | — | pool status: mode, flags, `token_expires_at=…` per row, bridge health, direct-limit state, quota ledger; tokens NEVER shown |
| `yt_events_tail` | `n?` | recent canonical webhook events from the journal |

`{text}` in `title`, `description` and comment text carries the run draft (`llm_output`) — the same convention as the other connectors.

## Events

| Event | When |
|---|---|
| `custom.youtube.post` | a video was published (`yt_publish_video`) |
| `custom.youtube.event` | a webhook delivery produced canonical events |
| `custom.youtube.webhook.rejected` | a delivery arrived without the `x-yt-bridge` trust header |
| `custom.youtube.refused` | any local fail-closed refusal (`QUOTA_BUDGET_EXCEEDED`, `DIRECT_MODE_LIMIT`, …) |

Canonical webhook event types: `video.published` and `unknown` (journalled with a raw excerpt, never fatal).

## Webhooks — PubSubHubbub, told honestly

There is no signature to verify and the connector does not pretend otherwise:
**PubSubHubbub delivers UNSIGNED ATOM feeds** — the trust anchor is the
loopback bridge plus the kernel ingest key:

1. The bridge answers the one-time **GET `hub.challenge` handshake** (the
   kernel's ingest door is POST-only) — but only when `hub.verify_token`
   matches `TARELGO_BRIDGE_VERIFY_TOKEN`, and it remembers the verified
   `hub.topic`.
2. Every POST the bridge forwards carries the **`x-yt-bridge` header ONLY
   when the delivered feed matches a verified topic**; anything else is
   forwarded without it.
3. `on_ingest` **refuses deliveries without `x-yt-bridge`** (401-style, audited
   as `custom.youtube.webhook.rejected`) — an unsigned ATOM from anywhere else
   never becomes a task.
4. Subscribe at Google's PubSubHubbub hub with topic
   `https://www.youtube.com/xml/feeds/videos.xml?channel_id=UC…` and callback
   `https://<bridge-host>/webhook/youtube`; `yt_events_tail` reads the
   journalled deliveries back.

Per-event task routing lives in the `yt_tasks_json` secret:

```json
{
  "video.published": {
    "agent_id": 3,
    "tree": {"act": "log_event", "params": {"message":
      "New video {{video_id}}: {{event_title}} by {{event_actor}}"}}
  }
}
```

Placeholders: `{{event_json}}`, `{{event_type}}`, `{{event_title}}`,
`{{event_text}}`, `{{event_actor}}`, `{{event_target}}`, `{{video_id}}`,
`{{channel_id}}`, `{{account_id}}`; a `"*"` key matches every type and the
agent id falls back to `yt_webhook_agent_id` (optionally set a
`"task_name"`). The hourly cap `yt_webhook_max_per_hour` (default 60) and a
body-hash dedupe window of one hour keep the door calm; PubSubHubbub
redelivers refused notifications, so a transient outage never eats an event
silently.

## Dolphin mode + the bridge sidecar

1. Install and enable the **`dolphin-connector`** plugin; make sure the
   Dolphin Anty desktop app is running and authorized on the machine
   (automation needs a paid Anty plan — Starter or higher).
2. For every channel either create a Dolphin profile and put its id into
   `profile_id`, or let `dolphin_ensure_account_profile` (namespace
   `"youtube"`) do the 1:1 binding for you.
3. Start the **bridge sidecar** on the machine that hosts Dolphin Anty:

   ```bash
   cd plugins/youtube-connector/bridge
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_TOKEN=<random shared secret> \
   TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
     python main.py serve --host 127.0.0.1 --port 8082
   ```

   The plugin talks to it at loopback (`yt_bridge_url` config, default
   `http://127.0.0.1:8082`); put the same shared secret into the
   `yt_bridge_token` secret. If AIA and Dolphin Anty live on different
   machines, tunnel the bridge to the AIA host's loopback, e.g.
   `ssh -L 8082:127.0.0.1:8082 dolphin-host`.

For webhook verification add `TARELGO_BRIDGE_VERIFY_TOKEN=<random>` and
`TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/youtube-connector?key=<key>`
(the full ingest-door URL is shown on the Plugins page once ingest is declared).
Video size is capped by `TARELGO_BRIDGE_MAX_VIDEO_MB` (default 2048 MB).

## Trail examples

```json
{"act": "yt_publish_video", "params": {"account": "main",
        "video_url": "https://cdn.example.io/tour.mp4",
        "title": "Studio tour: {text}",
        "tags": "studio, tour, 2026",
        "privacy_status": "public"}}
```

```json
{"act": "yt_set_thumbnail", "params": {"video_id": "{yt.video.video_id}",
        "image_url": "https://cdn.example.io/cover.png"}}
```

> **Tip (HITL):** a public video is public forever — put `wait_approval`
> right before `yt_publish_video` and let a human verdict be the publish gate.
> The scheduler working set (connector-scheduler 1.1.0) also accepts
> `yt_publish_video`, `yt_post_comment`, `yt_reply_comment` and `yt_set_moderation`
> as paced jobs.

## Security notes

- Tokens, refresh tokens and client secrets live only in the Fernet-encrypted
  `yt_accounts_json` secret + the fs-jailed refresh cache; `_scrub()` runs on
  every error path; the pool card shows booleans and `token_expires_at`,
  never values.
- WRITES never auto-retry on platform throttles (a blind publish retry would
  double-post); reads back off exponentially (1->2->4->8 s); every state-
  changing op is stamped `tarelgo:youtube-connector:v1` in `audit.jsonl`
  (append-only).
- Hosts are FIXED — `www.googleapis.com` for the Data API,
  `oauth2.googleapis.com` for tokens — a prompt-injected tree cannot aim
  tokens anywhere else. The bridge keeps proxy credentials inside the
  Dolphin profile config and its own process; unsigned ATOM feeds are
  refused at the ingest door unless the loopback bridge vouches for the
  topic with `x-yt-bridge`.

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector`,
  `dolphin-connector` 1.1.0 (`1.4.0-igtkreels`)
- Wave 3 — `connector-scheduler` and `connector-guard` — the pacing ladder
  and the fleet watchdog (`1.5.0-guardsched`)
- Wave 4 — `youtube-connector` (this plugin), `threads-connector`,
  `x-connector`, `pinterest-connector`, `linkedin-connector`,
  `media-asset-hub`, `account-warming` (`1.6.0-wave4`)
