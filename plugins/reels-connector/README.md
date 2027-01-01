# reels-connector (Instagram Reels Connector for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Focused Instagram **Reels** work — publish, like, comment, insights —
through the **official Graph API** with a **per-account transport
switch**:

- `direct` — plain HTTPS to `graph.facebook.com` (Instagram API with
  **Facebook Login** — the ONLY path with likes) or `graph.instagram.com`
  from AIA itself. Business/creator accounts only: personal accounts are
  refused with `PERSONAL_ACCOUNT_REQUIRES_DOLPHIN`.
- `dolphin` — the same operations routed through the account's
  **Dolphin Anty browser profile**: the local bridge sidecar resolves the
  profile's proxy at call time and performs the request THROUGH IT, so
  the IP Instagram sees stays the profile's IP. Built for pools of
  accounts that must never share a fingerprint, proxy or cookie jar.

Both transports implement the same contract — connect / execute / disconnect
— so trees and run variables never learn which mode is in play.

**The Reels publishing flow, strictly per the TZ:** create container
(`POST /{ig-user-id}/media`, `media_type=REELS`) -> poll `status_code`
until `FINISHED` -> publish (`POST /{ig-user-id}/media_publish`). Skipping
the poll is the single most common cause of **error 9007** ("container not
ready") — the connector ALWAYS polls, and quota refusals map to
structured codes: subcode 2207042 (code 9) -> `PUBLISH_LIMIT_24H`,
subcode 51 -> `PUBLISH_LIMIT_50`.

**Likes per the TZ:** `POST /{media-id}/likes` (and `/{comment-id}/likes`)
are supported for Reels, feed posts and carousels — but ONLY through the
Instagram API with **Facebook Login**. An account on the Instagram Login
path that asks for a like gets `LIKES_REQUIRE_FACEBOOK_LOGIN`, never a
fake failure.

**Quota honesty per the TZ:** the connector does NOT hardcode 100 or 50 —
`reels_publishing_limit` READS `content_publishing_limit` and reports the
ACTUAL `quota_total` / `quota_usage` from the live response.

Inbound side: webhooks on the `media`, `comments` and `mentions` fields
arrive on the kernel's `/ingest/reels-connector` door, are verified
**fail-closed** against the account's `app_secret`
(`X-Hub-Signature-256`), parsed into a canonical **AgentEvent** schema
(a media event counts as `reels.published` only when the payload really
says REELS; unknown payloads become `type: "unknown"` without crashing
anything) and can trigger REAL kernel tasks per event type.

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `graph.facebook.com` | the Facebook Login path — publishing AND likes |
| `network` | `graph.instagram.com` | the Instagram Login path (publishing/comments/insights without likes) |
| `network` | `127.0.0.1`, `localhost` | the local bridge sidecar (dolphin mode) |
| `secrets` | `reels_accounts_json` | the whole account pool, Fernet-encrypted at rest |
| `secrets` | `reels_tasks_json` | optional per-event tree map (webhook -> task) |
| `secrets` | `reels_bridge_token` | shared secret for the bridge (dolphin mode) |
| `fs` | yes | event journal, budgets, token cache under `data/plugins/reels-connector/` |
| `ingest` | yes | receives Reels webhook deliveries (Plugin API 1.4) |
| `tasks` | yes | webhook events can submit REAL kernel tasks |

No proxy passwords are ever stored here: in dolphin mode they live in the
Dolphin Anty profile config (where they belong) and are resolved by the
bridge at call time.

## The account pool — `reels_accounts_json` secret

```json
{
  "main": {
    "connection_mode": "direct",
    "login_path": "facebook_login",
    "account_type": "creator",
    "access_token": "EAAB…long-lived page token…",
    "ig_user_id": "17841400000000000",
    "app_id": "1234567890",
    "app_secret": "abc123def456…",
    "facebook_page_id": "1234567890",
    "profile_id": ""
  },
  "pool-1": {
    "connection_mode": "dolphin",
    "login_path": "facebook_login",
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
| `login_path` | `facebook_login` (default — required for likes) or `instagram_login` |
| `account_type` | `business`, `creator` or `personal` — `personal` + `direct` is ALWAYS refused |
| `access_token` | a long-lived token (60 days via `reels_refresh_token`); Fernet-encrypted, scrubbed from every log |
| `ig_user_id` | the numeric Instagram account id (17841…), also matches webhook entries for attribution |
| `app_id` / `app_secret` | the Meta app id + secret — the secret verifies webhook signatures (fail-closed); both are needed for the FB Login token exchange |
| `facebook_page_id` | the Facebook Page linked to the Instagram account (Facebook Login path) |
| `profile_id` | Dolphin Anty profile id — REQUIRED for dolphin mode (see the `dolphin-connector` plugin, namespace `reels`) |

The first account in the JSON is the default when an action omits `account`.

## The built-in validation rules (per the TZ)

1. **Personal accounts never run direct.** `account_type: personal` +
   `connection_mode: direct` -> `PERSONAL_ACCOUNT_REQUIRES_DOLPHIN`.
2. **Likes ride the Facebook Login path only.** `reels_like` /
   `reels_unlike` / `reels_like_comment` on an `instagram_login` account
   -> `LIKES_REQUIRE_FACEBOOK_LOGIN` (+ hint to switch the path or go
   dolphin).
3. **The direct-mode pool rule.** `direct_accounts_limit` (default 1)
   + `direct_mode_policy` (`refuse` fail-closed default / `warn` loud
   journal marks) — mass work without browser isolation is structurally
   prevented.
4. **The bridge is never faked.** A dolphin-mode call to a dead bridge
   returns `DOLPHIN_UNAVAILABLE` + the exact start command.

## Setup — direct mode (one business/creator account)

1. **Meta App**: developers.facebook.com -> Create App (type *Business*).
   Note the **App ID** and **App Secret** (App settings -> Basic).
2. **Token**: Graph API Explorer -> select your app -> generate a user
   token with `instagram_basic`, `instagram_content_publish`,
   `instagram_manage_comments`, `instagram_manage_insights` -> exchange
   for a **long-lived token** (60 days) -> `GET /me/accounts` -> the
   **long-lived page token** of the Facebook Page linked to the Instagram
   account. Paste it into `access_token`, plus `ig_user_id`, `app_id`,
   `app_secret`, `facebook_page_id`.
3. Fill `reels_accounts_json` as above, press Save.

## Setup — dolphin mode (pools and personal accounts)

1. Install and enable the **`dolphin-connector`** plugin; make sure the
   Dolphin Anty desktop app is running and authorized on the machine
   (automation needs a paid Anty plan — Starter or higher).
2. For every account either create a Dolphin profile and put its id into
   `profile_id`, or let `dolphin_ensure_account_profile` with
   `namespace: "reels"` do the 1:1 binding for you.
3. Start the **bridge sidecar** on the machine that hosts Dolphin Anty:

   ```bash
   cd plugins/reels-connector/bridge
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_TOKEN=<random shared secret> \
   TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
     python main.py serve --host 127.0.0.1 --port 8081
   ```

   The plugin talks to it at loopback (`bridge_url` config, default
   `http://127.0.0.1:8081`); put the same shared secret into the
   `reels_bridge_token` secret. If AIA and Dolphin Anty live on different
   machines, tunnel the bridge to the AIA host's loopback (e.g.
   `ssh -L 8081:127.0.0.1:8081 dolphin-host`) — the plugin only ever
   calls loopback, by design.

## Webhooks (Reels published / comments / mentions IN)

The kernel ingest door is POST-only, but Meta verifies a callback URL with
a one-time **GET** `hub.challenge` handshake — the bridge answers it:

1. Bridge env: `TARELGO_BRIDGE_VERIFY_TOKEN=<random>` and
   `TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/reels-connector?key=<key>`.
2. Meta App dashboard -> Webhooks -> object **Instagram** -> callback URL
   `https://<bridge-host>/webhook/reels`, verify token =
   `TARELGO_BRIDGE_VERIFY_TOKEN`; subscribe to `media`, `comments`,
   `mentions`.
3. Every forwarded delivery is verified against the account's
   `app_secret`. Missing secret or bad signature -> refused (401-style) +
   audited (`custom.reels.webhook.rejected_no_secret` /
   `custom.reels.webhook.rejected_bad_hmac`). Meta retries refused
   deliveries, so a transient outage never eats an event silently.

Canonical events land in the fs-jailed journal (`events.jsonl`) and on the
event bus; `reels_events_tail` reads them back into trees. Per-event task
routing lives in the `reels_tasks_json` secret:

```json
{
  "reels.published": {
    "agent_id": 3,
    "task_name": "Reels metrics patrol",
    "tree": {"act": "log_event", "params": {"message":
      "New Reel from {{account_id}}: {{event_target}}"}}
  }
}
```

Placeholders: `{{event_json}}`, `{{event_type}}`, `{{event_text}}`,
`{{event_actor}}`, `{{event_target}}`, `{{account_id}}`. A `"*"` key
matches every type. Agent id falls back to the `webhook_agent_id` config.

Canonical AgentEvent types produced: `reels.published` (media events that
really say REELS), `comment.created` / `comment.updated` /
`comment.removed`, `mention.created`, `unknown` (anything Meta invents
later — journaled, never fatal).

## Actions

| Action | Params | Result |
|---|---|---|
| `reels_publish` | `video_url` (public), `caption` (`{text}` = run draft), `cover_url?`, `share_to_feed?`, `account?` | the strict 3-step container flow; `{reels.post}` = `{media_id, container_id, permalink, account}` |
| `reels_publishing_limit` | `account?` | `{reels.publishing_limit}` — ACTUAL quota_total / quota_usage from the live response |
| `reels_read_reels` | `limit?≤50`, `account?` | `{reels.media}` — recent Reels (client-side REELS filter) |
| `reels_read_comments` | `media_id`, `limit?≤100`, `account?` | `{reels.comments}` |
| `reels_reply_comment` | `comment_id`, `message`, `account?` | reply id |
| `reels_hide_comment` | `comment_id`, `hide?=true`, `account?` | hide/unhide a comment |
| `reels_delete_comment` | `comment_id`, `account?` | delete (needs `instagram_manage_comments`) |
| `reels_like` | `media_id`, `account?` | FB Login path ONLY; `{reels.likes}` semantics: works for Reels, feed posts and carousels |
| `reels_unlike` | `media_id`, `account?` | FB Login path ONLY |
| `reels_like_comment` | `comment_id`, `account?` | FB Login path ONLY |
| `reels_metrics` | `media_id`, `metrics?`, `account?` | `{reels.metrics}` (plays, likes, comments, saved, shares, total_interactions) |
| `reels_refresh_token` | `account?` | long-lived refresh (60 days) cached in the fs jail |
| `reels_accounts` | — | pool status: mode, login path, flags, bridge health, direct-limit state; tokens NEVER shown |
| `reels_events_tail` | `n?` | recent canonical webhook events |

## Tree recipes

```json
{"act": "reels_publish", "params": {"account": "main",
        "video_url": "https://cdn.example.io/reel.mp4",
        "caption": "New drop: {text}", "share_to_feed": "yes"}}
```

```json
{"act": "reels_publishing_limit", "params": {"account": "main"}}
```

```json
{"act": "wait_approval", "params": {"prompt": "Publish this Reel?",
         "via": "telegram"}}
```

> **Tip (HITL):** a Reel is public the second `media_publish` answers —
> put `wait_approval` right before `reels_publish` and let a human
> verdict be the publish gate.

## Rate limits, honesty, security

- **Local hourly guard before the platform's own:** `calls_per_hour`
  (default 200 — the platform-wide per-user budget) — the connector
  refuses locally with `RATE_BUDGET_EXCEEDED` instead of burning
  refused calls.
- **Container polling, always:** `container_poll_seconds` /
  `container_timeout_seconds` — error 9007 cannot happen from this
  connector because it never publishes an unfinished container.
- **Quota errors are structured:** subcode 2207042 / code 9 ->
  `PUBLISH_LIMIT_24H`, subcode 51 -> `PUBLISH_LIMIT_50`, 9007 ->
  `CONTAINER_NOT_READY`; the ACTUAL quota is one `reels_publishing_limit`
  call away (no hardcoded 100/50).
- Graph throttle codes (4 / 17 / 32 / 613) get an exponential backoff
  (1->2->4->8 s) on **reads**; a **write** refuses loudly on the first
  hit — a blind publish retry would double-post, and the connector never
  risks that.
- Every refusal is a structured code a tree can branch on:
  `BAD_CONFIG`, `PERSONAL_ACCOUNT_REQUIRES_DOLPHIN`,
  `LIKES_REQUIRE_FACEBOOK_LOGIN`, `DIRECT_MODE_LIMIT`,
  `DOLPHIN_UNAVAILABLE` (+ hint), `RATE_BUDGET_EXCEEDED`,
  `CONTAINER_TIMEOUT`, `CONTAINER_FAILED` — all scrubbed of tokens and
  secrets first.
- Tokens and app secrets live only in the Fernet store + the fs-jailed
  refresh cache; `_scrub()` runs on every error path; `reels_accounts`
  shows flags, never values.
- The bridge keeps proxy credentials inside the Dolphin profile config
  and its own process; nothing proxy-related is ever journalled.

## Honest limits

- Publishing uses a **publicly reachable `video_url`** (URL-based
  container upload); raw multipart binary upload is not possible through
  the kernel transport and is not faked.
- Reel containers live 24 h; the connector waits up to
  `container_timeout_seconds` and then fails with `CONTAINER_TIMEOUT` —
  a stuck container is reported, never waited on forever.
- Likes exist ONLY on the Facebook Login path (the TZ is explicit);
  `instagram_login` accounts get the structured refusal, not an error
  page.
- `reels_read_reels` filters client-side on the `media_product_type`
  Meta returns — the `/media` edge has no server-side product-type
  filter, and none is invented here.
- In dolphin mode the reliable path is the proxied Graph call; CDP page
  jobs (`bridge` `POST /page`) are a generic primitive with an
  instagram.com-only origin allowlist — UI scraping recipes are
  deliberately not hardcoded here.
