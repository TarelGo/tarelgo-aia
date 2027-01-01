# instagram-connector (Instagram Connector for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Publishes, reads, replies and messages on Instagram through the **official
Instagram APIs** with a **per-account transport switch**:

- `direct` — plain HTTPS to `graph.instagram.com` (Instagram API with
  Instagram Login) or `graph.facebook.com` (Instagram API with Facebook
  Login) from AIA itself. Minimal overhead, zero local components.
  **Business/creator accounts only** — personal accounts are refused
  with `PERSONAL_ACCOUNT_REQUIRES_DOLPHIN` because the official API
  gives them no publishing, comment-management or DM endpoints at all.
- `dolphin` — the same operations routed through the account's
  **Dolphin Anty browser profile**: the local bridge sidecar resolves the
  profile's proxy at call time and performs the request THROUGH IT, so
  the IP Instagram sees stays the profile's IP. Built for pools of
  accounts (including personal ones) that must never share a fingerprint,
  proxy or cookie jar.

Both transports implement the same contract — connect / execute / disconnect
— so trees and run variables never learn which mode is in play. Switching a
single account is one JSON field in the account pool.

Publishing follows the **container flow strictly**: create container ->
poll `status_code` until `FINISHED` -> `media_publish`. Publishing without
polling is the classic **error 9007** ("container not ready") — the poll
loop makes that mistake impossible. Publishing-quota refusals map to
structured codes (`PUBLISH_LIMIT_24H`, `PUBLISH_LIMIT_50`).

Inbound side: Instagram webhooks arrive on the kernel's
`/ingest/instagram-connector` door, are verified **fail-closed** against
the account's `app_secret` (`X-Hub-Signature-256`), parsed into a canonical
**AgentEvent** schema (unknown payloads become `type: "unknown"` without
crashing anything) and can trigger REAL kernel tasks per event type.

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `graph.instagram.com`, `api.instagram.com` | the Instagram Login path (Graph + short-token exchange) |
| `network` | `graph.facebook.com` | the Facebook Login path (needed for likes and IG Messaging with FB permissions) |
| `network` | `127.0.0.1`, `localhost` | the local bridge sidecar (dolphin mode) |
| `secrets` | `ig_accounts_json` | the whole account pool, Fernet-encrypted at rest |
| `secrets` | `ig_tasks_json` | optional per-event tree map (webhook -> task) |
| `secrets` | `ig_bridge_token` | shared secret for the bridge (dolphin mode) |
| `fs` | yes | event journal, budgets, hashtag window, token cache under `data/plugins/instagram-connector/` |
| `ingest` | yes | receives Instagram webhook deliveries (Plugin API 1.4) |
| `tasks` | yes | webhook events can submit REAL kernel tasks |

No proxy passwords are ever stored here: in dolphin mode they live in the
Dolphin Anty profile config (where they belong) and are resolved by the
bridge at call time.

## The account pool — `ig_accounts_json` secret

```json
{
  "main": {
    "connection_mode": "direct",
    "login_path": "instagram_login",
    "account_type": "business",
    "access_token": "IGQVJ…long-lived Instagram token…",
    "ig_user_id": "17841400000000000",
    "app_secret": "abc123def456…",
    "app_id": "",
    "facebook_page_id": "",
    "profile_id": ""
  },
  "pool-1": {
    "connection_mode": "dolphin",
    "login_path": "instagram_login",
    "account_type": "personal",
    "access_token": "EAAB…",
    "ig_user_id": "17841400000000111",
    "app_secret": "abc123def456…",
    "facebook_page_id": "",
    "profile_id": "42"
  }
}
```

| Field | Meaning |
|---|---|
| `connection_mode` | `direct` or `dolphin` (per account — the pool can mix modes) |
| `login_path` | `instagram_login` (Instagram API with Instagram Login) or `facebook_login` (Instagram API with Facebook Login — required for likes, see the reels-connector) |
| `account_type` | `business`, `creator` or `personal` — `personal` + `direct` is ALWAYS refused |
| `access_token` | a long-lived token (60 days via `ig_refresh_token`); Fernet-encrypted, scrubbed from every log |
| `ig_user_id` | the numeric Instagram account id (17841…), also matches webhook entries for attribution |
| `app_secret` | the Meta app secret — used ONLY to verify webhook signatures (fail-closed: no secret configured = deliveries refused) |
| `app_id` | Meta app id — needed only for the FB Login `fb_exchange_token` refresh |
| `facebook_page_id` | optional, for the FB Login path |
| `profile_id` | Dolphin Anty profile id — REQUIRED for dolphin mode (see the `dolphin-connector` plugin, namespace `instagram`) |

The first account in the JSON is the default when an action omits `account`.

## The built-in validation rules (anti-blunder, per the TZ)

1. **Personal accounts never run direct.** `account_type: personal` +
   `connection_mode: direct` -> `PERSONAL_ACCOUNT_REQUIRES_DOLPHIN`, no
   policy can override it.
2. **The direct-mode pool rule.** `direct_accounts_limit` (default 1):
   how many accounts may run direct; over the limit,
   `direct_mode_policy` decides — **`refuse`** (default, fail-closed:
   `DIRECT_MODE_LIMIT` + hint to switch the pool to dolphin) or
   **`warn`** (explicit admin decision; every such call is marked risky
   in the journal and event bell).
3. **Dolphin without a profile fails loud.** `dolphin` mode without
   `profile_id` -> `BAD_CONFIG` with a hint to
   `dolphin_ensure_account_profile` (namespace `instagram`).
4. **The bridge is never faked.** A dolphin-mode call to a dead bridge
   returns `DOLPHIN_UNAVAILABLE` + the exact start command.

## Setup — direct mode (one business/creator account)

1. **Meta App**: developers.facebook.com -> Create App (type *Business*).
   Note the **App Secret** (App settings -> Basic).
2. **Token (Instagram Login path)**: product *Instagram API with
   Instagram Login* -> authorize -> short-lived token -> exchange:
   `GET https://graph.instagram.com/access_token?grant_type=ig_exchange_token&client_secret=…`
   -> a **60-day long-lived token**. Paste it into `access_token`,
   `ig_user_id` and `app_secret`.
3. **Token (Facebook Login path)**: Graph API Explorer -> user token with
   `instagram_basic`, `instagram_content_publish`, `instagram_manage_comments`,
   `instagram_manage_insights` -> long-lived exchange -> `GET /me/accounts`
   -> the page token of the linked Facebook Page. Add `app_id` for the
   refresh action.
4. Fill `ig_accounts_json` as above, press Save.
5. Advanced Access (App Review + Business Verification) is needed before
   OTHER people's accounts may use the app — one own account works with
   standard access while the app is in development.

## Setup — dolphin mode (pools and personal accounts)

1. Install and enable the **`dolphin-connector`** plugin; make sure the
   Dolphin Anty desktop app is running and authorized on the machine
   (automation needs a paid Anty plan — Starter or higher).
2. For every Instagram account either create a Dolphin profile and put its
   id into `profile_id`, or let `dolphin_ensure_account_profile` with
   `namespace: "instagram"` do the 1:1 binding for you.
3. Start the **bridge sidecar** on the machine that hosts Dolphin Anty:

   ```bash
   cd plugins/instagram-connector/bridge
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_TOKEN=<random shared secret> \
   TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
     python main.py serve --host 127.0.0.1 --port 8079
   ```

   The plugin talks to it at loopback (`bridge_url` config, default
   `http://127.0.0.1:8079`); put the same shared secret into the
   `ig_bridge_token` secret. If AIA and Dolphin Anty live on different
   machines, tunnel the bridge to the AIA host's loopback (e.g.
   `ssh -L 8079:127.0.0.1:8079 dolphin-host`) — the plugin only ever calls
   loopback, by design.

## Webhooks (comments / messages / mentions IN)

The kernel ingest door is POST-only, but Meta verifies a callback URL with
a one-time **GET** `hub.challenge` handshake — the bridge answers it:

1. Bridge env: `TARELGO_BRIDGE_VERIFY_TOKEN=<random>` and
   `TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/instagram-connector?key=<key>`
   (the full URL with the per-plugin key is shown on the Plugins page the
   moment ingest is declared).
2. Meta App dashboard -> Webhooks -> object **Instagram** -> callback URL
   `https://<bridge-host>/webhook/instagram`, verify token =
   `TARELGO_BRIDGE_VERIFY_TOKEN`; subscribe to `comments`, `messages`,
   `mentions` (and `live_comments` with Advanced Access).
3. Every forwarded delivery is verified against the account's
   `app_secret`. Missing secret or bad signature -> refused (401-style) +
   audited (`custom.instagram.webhook.rejected_no_secret` /
   `custom.instagram.webhook.rejected_bad_hmac`). Meta retries refused
   deliveries, so a transient outage never eats an event silently.

Canonical events land in the fs-jailed journal (`events.jsonl`) and on the
event bus; `ig_events_tail` reads them back into trees. Per-event task
routing lives in the `ig_tasks_json` secret:

```json
{
  "comment.created": {
    "agent_id": 3,
    "task_name": "IG comment patrol",
    "tree": {"act": "log_event", "params": {"message":
      "IG comment from {{event_actor}}: {{event_text}} ({{event_target}})"}}
  }
}
```

Placeholders: `{{event_json}}`, `{{event_type}}`, `{{event_text}}`,
`{{event_actor}}`, `{{event_target}}`, `{{account_id}}`. A `"*"` key
matches every type. Agent id falls back to the `webhook_agent_id` config.

Canonical AgentEvent types produced: `comment.created` / `comment.updated`
/ `comment.removed`, `mention.created`, `live_comment.created`,
`story.insight`, `post.created`, `message.received` / `message.echo` /
`message.reaction` / `message.postback` / `message.seen`, `unknown`
(anything Meta invents later — journaled, never fatal).

## Actions

| Action | Params | Result |
|---|---|---|
| `ig_publish` | `media_type` (photo/video/reel/story/carousel), `image_url?`, `video_url?`, `children_urls?` (JSON list of 2-10 URLs), `caption`, `cover_url?`, `share_to_feed?`, `account?` | the strict container flow; `{ig.post}` = `{media_id, container_id, media_type, permalink, account}` |
| `ig_read_profile` | `account?` | `{ig.profile}` (username, account_type, followers, media count) |
| `ig_read_media` | `limit?≤50`, `account?` | `{ig.media}` rows (id, caption, type, product type, permalink, like/comment counts) |
| `ig_read_comments` | `media_id`, `limit?≤100`, `account?` | `{ig.comments}` |
| `ig_reply_comment` | `comment_id`, `message`, `account?` | reply id |
| `ig_hide_comment` | `comment_id`, `hide?=true`, `account?` | hide/unhide a comment |
| `ig_delete_comment` | `comment_id`, `account?` | delete (needs `instagram_manage_comments`) |
| `ig_send_dm` | `recipient_id` (IGSID), `text`, `account?` | DM send, paced to 2/s (`dm_per_second`) |
| `ig_metrics` | `media_id?` (omit for account-level), `metrics?`, `account?` | `{ig.metrics}` insights |
| `ig_hashtag_search` | `query` (without #), `fetch_media?`, `edge?` (recent/top), `limit?`, `account?` | `{ig.hashtag}`; guarded by the 30-unique-tags/7-days window + 200/h discovery cap |
| `ig_refresh_token` | `account?` | long-lived refresh (60 days) cached in the fs jail |
| `ig_publishing_limit` | `account?` | `{ig.publishing_limit}` — quota_total / quota_usage from the actual response |
| `ig_accounts` | — | pool status: mode, login path, account type, flags, bridge health, direct-limit state; tokens NEVER shown |
| `ig_events_tail` | `n?` | recent canonical webhook events |

## Tree recipes

```json
{"act": "ig_publish", "params": {"account": "main",
        "media_type": "reel", "video_url": "https://cdn.example.io/r.mp4",
        "caption": "New drop: {text}", "share_to_feed": "yes"}}
```

```json
{"act": "ig_read_comments", "params": {"media_id": "{ig.post.media_id}"}}
```

```json
{"act": "wait_approval", "params": {"prompt": "Publish this Reel?",
         "via": "telegram"}}
```

> **Tip (HITL):** Stories and Reels are public forever once posted — put
> `wait_approval` right before `ig_publish` and let a human verdict be
> the publish gate.

## Rate limits, honesty, security

- **Local guards before the platform's own:** a daily call budget per
  account (`daily_call_budget`, default 4800 — the official ceiling is
  4800 x impressions), discovery capped 200/h (`discovery_per_hour`),
  DMs paced 2/s (`dm_per_second`), hashtag search held to the official
  **30 unique hashtags per rolling 7 days** window
  (`HASHTAG_WINDOW_LIMIT` refuses the 31st NEW tag; repeat tags are free).
- Graph throttle codes (4 / 17 / 32 / 613) get an exponential backoff
  (1->2->4->8 s) on **reads**; a **write** refuses loudly on the first
  hit — a blind publish retry would double-post, and the connector never
  risks that.
- Publishing quota errors map to structured codes:
  subcode 2207042 / code 9 -> `PUBLISH_LIMIT_24H`, subcode 51 ->
  `PUBLISH_LIMIT_50`, 9007 -> `CONTAINER_NOT_READY`.
- Every refusal is a structured code a tree can branch on:
  `BAD_CONFIG`, `PERSONAL_ACCOUNT_REQUIRES_DOLPHIN`, `DIRECT_MODE_LIMIT`,
  `DOLPHIN_UNAVAILABLE` (+ hint), `RATE_BUDGET_EXCEEDED`,
  `HASHTAG_WINDOW_LIMIT`, `CONTAINER_TIMEOUT`, `CONTAINER_FAILED` —
  all scrubbed of tokens and secrets first.
- Tokens and app secrets live only in the Fernet store + the fs-jailed
  refresh cache; `_scrub()` runs on every error path; `ig_accounts` shows
  flags, never values.
- The bridge keeps proxy credentials inside the Dolphin profile config
  and its own process; nothing proxy-related is ever journalled.

## Honest limits

- Media publishing uses **publicly reachable URLs** (`image_url`,
  `video_url`, `children_urls`) — the URL-based container upload; raw
  multipart binary upload is not possible through the kernel transport
  and is not faked.
- Container media must match the official specs (formats, aspect ratios,
  durations); the container itself rejects mismatches with a clear
  `CONTAINER_FAILED` message.
- `live_comments` needs Advanced Access; `story_insights` only exists for
  stories older than 24 h. The connector surfaces what Meta grants and
  refuses nothing silently.
- In dolphin mode the reliable path is the proxied Graph call — the
  account's access token rides the profile's proxy. CDP page jobs
  (`bridge` `POST /page`) are a generic primitive with an instagram.com
  -only origin allowlist; UI scraping recipes change with every Instagram
  redesign and are deliberately not hardcoded here.
