# tiktok-connector (TikTok Connector for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Publishes, reads metrics, receives signed webhooks and performs social
actions on TikTok through the **official Content Posting API** with a
**per-account transport switch**:

- `direct` — plain HTTPS to `open.tiktokapis.com` from AIA itself.
  Publishing (video / photo) and metric reads for accounts under an
  **audited** app. Without the audit every direct post is **forced to
  privacy SELF_ONLY** (invisible to everyone but the creator) with a loud
  warning — the connector states that instead of surprising the tree.
  **Likes, follows and comment replies have NO official API endpoints**
  — direct mode refuses them with `ACTION_REQUIRES_DOLPHIN`.
- `dolphin` — the social actions (like / unlike / follow / unfollow /
  comment) run through the account's **Dolphin Anty browser profile**: the
  local bridge sidecar drives tiktok.com pages over CDP from the
  profile's own IP and fingerprint, performs proxied API calls and
  carries binary FILE_UPLOAD chunks the kernel transport cannot.

Both transports implement the same contract — connect / execute / disconnect
— so trees and run variables never learn which mode is in play.

**Token lifecycle, automatic:** a TikTok access token lives **24 h**, the
refresh token **365 days**. The connector refreshes automatically (fs-jail
cache, one forced refresh+retry on invalid-token errors), so a patrol tree
never dies of an expired token. `tt_refresh_token` forces a refresh on
demand.

Inbound side: TikTok webhooks arrive on the kernel's
`/ingest/tiktok-connector` door, are verified **fail-closed** against the
account's `client_secret` (`TikTok-Signature: t=<ts>,s=<hex>` — HMAC-SHA256
of `<ts>.<body>` with a replay window), parsed into a canonical
**AgentEvent** schema (unknown payloads become `type: "unknown"` without
crashing anything) and can trigger REAL kernel tasks per event type.

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `open.tiktokapis.com` | the fixed API host (direct mode; a prompt-injected tree cannot aim the tokens anywhere else) |
| `network` | `127.0.0.1`, `localhost` | the local bridge sidecar (dolphin mode) |
| `secrets` | `tt_accounts_json` | the whole account pool, Fernet-encrypted at rest |
| `secrets` | `tt_tasks_json` | optional per-event tree map (webhook -> task) |
| `secrets` | `tt_bridge_token` | shared secret for the bridge (dolphin mode) |
| `fs` | yes | event journal, budgets, token cache under `data/plugins/tiktok-connector/` |
| `ingest` | yes | receives TikTok webhook deliveries (Plugin API 1.4) |
| `tasks` | yes | webhook events can submit REAL kernel tasks |

No proxy passwords are ever stored here: in dolphin mode they live in the
Dolphin Anty profile config (where they belong) and are resolved by the
bridge at call time.

## The account pool — `tt_accounts_json` secret

```json
{
  "main": {
    "connection_mode": "direct",
    "client_key": "sbv1234567890abcdef",
    "client_secret": "tsv0123456789abcdef0123456789abcdef",
    "access_token": "act.a1b2c3…24h token…",
    "refresh_token": "rt.9f8e7d…365-day token…",
    "open_id": "7234509876543210987",
    "app_audited": true,
    "profile_id": ""
  },
  "pool-1": {
    "connection_mode": "dolphin",
    "client_key": "sbv1234567890abcdef",
    "client_secret": "tsv0123…",
    "access_token": "act.a1b2c3…",
    "refresh_token": "rt.9f8e7d…",
    "open_id": "7234509876543210988",
    "app_audited": false,
    "profile_id": "42"
  }
}
```

| Field | Meaning |
|---|---|
| `connection_mode` | `direct` or `dolphin` (per account — the pool can mix modes) |
| `client_key` / `client_secret` | the TikTok app credentials; the secret is used ONLY for webhook signature verification and the token refresh |
| `access_token` | the current access token (24 h — the connector keeps a fresher one in its fs-jail cache automatically) |
| `refresh_token` | the 365-day refresh token — REQUIRED for automatic renewal |
| `open_id` | the creator's TikTok open id |
| `app_audited` | `true` when the app passed the TikTok audit; `false` forces every direct post to SELF_ONLY (loudly) |
| `profile_id` | Dolphin Anty profile id — REQUIRED for dolphin mode (see the `dolphin-connector` plugin, namespace `tiktok`) |

The first account in the JSON is the default when an action omits `account`.

## The built-in validation rules (per the TZ)

1. **Social actions are dolphin-only.** `tt_like` / `tt_unlike` /
   `tt_follow` / `tt_unfollow` / `tt_comment` on a direct account ->
   `ACTION_REQUIRES_DOLPHIN` (the official API has no such endpoints and
   the connector refuses to fake them).
2. **The unaudited-app warning.** Without `app_audited: true`, every
   direct publish is forced to `SELF_ONLY` and the result text carries a
   WARNING; the journal and event bell mark every such post.
3. **The direct-mode pool rule.** `direct_accounts_limit` (default 1)
   + `direct_mode_policy` (`refuse` fail-closed default / `warn` loud
   journal marks) — mass work without browser isolation is structurally
   prevented, the refusal message suggests the dolphin switch.
4. **The bridge is never faked.** A dolphin-mode call to a dead bridge
   returns `DOLPHIN_UNAVAILABLE` + the exact start command.

## Setup — direct mode (one audited account)

1. **TikTok app**: developers.tiktok.com -> Manage apps -> add the
   **Content Posting API** product (+ Login Kit); request the audit for
   `video.upload` / `video.publish` scopes. Until the audit passes, set
   `app_audited: false` and accept SELF_ONLY posts.
2. **Login Kit flow**: authorize the creator -> receive `code` -> exchange
   `POST https://open.tiktokapis.com/v2/oauth/token/` ->
   `access_token` (24 h) + `refresh_token` (365 d) + `open_id`.
   Paste all three plus `client_key` / `client_secret` into
   `tt_accounts_json`.
3. The connector refreshes the access token automatically — no cron, no
   manual re-auth every day.

## Setup — dolphin mode (pools, likes, comments)

1. Install and enable the **`dolphin-connector`** plugin; make sure the
   Dolphin Anty desktop app is running and authorized on the machine
   (automation needs a paid Anty plan — Starter or higher).
2. For every TikTok account either create a Dolphin profile (logged into
   that TikTok account) and put its id into `profile_id`, or let
   `dolphin_ensure_account_profile` with `namespace: "tiktok"` bind a
   freshly created one 1:1.
3. Start the **bridge sidecar** on the machine that hosts Dolphin Anty:

   ```bash
   cd plugins/tiktok-connector/bridge
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_TOKEN=<random shared secret> \
   TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
     python main.py serve --host 127.0.0.1 --port 8080
   ```

   The plugin talks to it at loopback (`bridge_url` config, default
   `http://127.0.0.1:8080`); put the same shared secret into the
   `tt_bridge_token` secret. If AIA and Dolphin Anty live on different
   machines, tunnel the bridge to the AIA host's loopback (e.g.
   `ssh -L 8080:127.0.0.1:8080 dolphin-host`) — the plugin only ever
   calls loopback, by design.

## Webhooks (comment / publish events IN)

TikTok validates the callback with a one-time POST — the bridge answers
it in place and forwards real deliveries:

1. Bridge env: `TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/tiktok-connector?key=<key>`
   (the full URL with the per-plugin key is shown on the Plugins page the
   moment ingest is declared).
2. TikTok developer portal -> Webhooks -> callback URL
   `https://<bridge-host>/webhook/tiktok`; subscribe to `comment.update`,
   `video.publish.complete`, `video.publish.failed` and others. The
   registration validation POST is answered by the bridge automatically.
3. Every forwarded delivery is verified against the account's
   `client_secret` (`TikTok-Signature`, HMAC-SHA256 of `<ts>.<body>`,
   replay window `webhook_max_age_s`, default 600 s). Missing secret or
   bad/stale signature -> refused (401-style) + audited
   (`custom.tiktok.webhook.rejected_no_secret` /
   `custom.tiktok.webhook.rejected_bad_hmac`). TikTok retries refused
   deliveries for up to 72 h, so a transient outage never eats an event
   silently; duplicates inside the dedupe window are dropped.

Canonical events land in the fs-jailed journal (`events.jsonl`) and on the
event bus; `tt_events_tail` reads them back into trees. Per-event task
routing lives in the `tt_tasks_json` secret:

```json
{
  "comment.updated": {
    "agent_id": 3,
    "task_name": "TikTok comment patrol",
    "tree": {"act": "log_event", "params": {"message":
      "TikTok comment from {{event_actor}}: {{event_text}} ({{event_target}})"}}
  }
}
```

Placeholders: `{{event_json}}`, `{{event_type}}`, `{{event_text}}`,
`{{event_actor}}`, `{{event_target}}`, `{{account_id}}`. A `"*"` key
matches every type. Agent id falls back to the `webhook_agent_id` config.

Canonical AgentEvent types produced: `post.published`, `post.failed`
(with the official fail_reason in `text`), `comment.created` /
`comment.updated` / `comment.removed`, `reaction.added` /
`reaction.removed`, `follow.created`, `unknown` (anything TikTok invents
later — journaled, never fatal).

## Actions

| Action | Params | Result |
|---|---|---|
| `tt_publish_video` | `video_url` (public, PULL_FROM_URL), `title` (≤2200, `{text}` = run draft), `privacy_level?`, `disable_comment?`, `disable_duet?`, `disable_stitch?`, `account?` | init accepted -> `{tt.publish}` = `{publish_id, kind, privacy, account}`; unaudited apps: forced SELF_ONLY + WARNING |
| `tt_publish_photo` | `photo_images` (JSON list of 1-35 public URLs), `title?` (≤90), `description?` (≤4000), `privacy_level?`, `account?` | DIRECT_POST photo init -> `{tt.publish}` |
| `tt_publish_status` | `publish_id`, `account?` | `{tt.status}`: `PROCESSING_DOWNLOAD` / `PUBLISH_COMPLETE` / `FAILED` + official fail_reason hints (spam_risk_too_many_posts = the ~15 posts/24h ceiling) |
| `tt_read_user` | `fields?`, `account?` | `{tt.user}` (followers, likes, video count) |
| `tt_read_videos` | `video_ids?` (JSON list, query mode), `count?` (recent-list mode), `fields?`, `account?` | `{tt.videos}` metrics rows |
| `tt_like` / `tt_unlike` | `video_url` or `video_id`, `account?` | dolphin ONLY: CDP click over the profile; `DOM_NOT_FOUND` -> honest `SELECTOR_NOT_FOUND` |
| `tt_follow` / `tt_unfollow` | `profile_url` or `username`, `account?` | dolphin ONLY, same contract |
| `tt_comment` | `video_url` or `video_id`, `text` (`{text}` = draft), `account?` | dolphin ONLY, same contract |
| `tt_refresh_token` | `account?` | force a refresh now (normally automatic) |
| `tt_accounts` | — | pool status: mode, audit flag, token/refresh state, bridge health, direct-limit state; secrets NEVER shown |
| `tt_events_tail` | `n?` | recent canonical webhook events |

## Tree recipes

```json
{"act": "tt_publish_video", "params": {"account": "main",
        "video_url": "https://cdn.example.io/clip.mp4",
        "title": "Behind the scenes: {text}"}}
```

```json
{"act": "tt_publish_status", "params": {"publish_id": "{tt.publish.publish_id}"}}
```

```json
{"act": "wait_approval", "params": {"prompt": "Like this video from the pool?",
         "via": "telegram"}}
```

> **Tip (HITL):** social actions are exactly what platform anti-abuse
> looks for — put `wait_approval` before a `tt_like` burst, or route the
> burst through a tree-level loop with delays.

## Rate limits, honesty, security

- **Local per-class guards before TikTok's own:** publish-init 6/min,
  reads 20/min, status polls 30/min per access token
  (`init_per_minute` / `read_per_minute` / `status_per_minute`) — the
  connector refuses locally with `RATE_BUDGET_EXCEEDED` instead of
  burning 429s.
- Rate-limit errors get an exponential backoff (1->2->4->8 s) on
  **reads**; a **write** refuses loudly on the first hit — a blind
  publish retry would double-post, and the connector never risks that.
- Publish failures are surfaced with the official fail_reason and a hint
  (`spam_risk_too_many_posts` -> the ~15 posts/24h ceiling, `auth_removed`
  -> the creator removed the app, `video_pull_failed` -> the URL was not
  downloadable).
- Every refusal is a structured code a tree can branch on:
  `BAD_CONFIG`, `DIRECT_MODE_LIMIT`, `ACTION_REQUIRES_DOLPHIN`,
  `DOLPHIN_UNAVAILABLE` (+ hint), `TOKEN_REFRESH_FAILED`,
  `RATE_BUDGET_EXCEEDED`, `SELECTOR_NOT_FOUND` — all scrubbed of tokens
  and secrets first.
- Tokens live only in the Fernet store + the fs-jailed refresh cache;
  `_scrub()` runs on every error path; `tt_accounts` shows flags, never
  values.
- The bridge keeps proxy credentials inside the Dolphin profile config
  and its own process; nothing proxy-related is ever journalled.

## Honest limits

- Publishing uses **PULL_FROM_URL** through the kernel transport — the
  media URL must be publicly reachable and on a domain verified in the
  TikTok portal. Binary **FILE_UPLOAD** is possible ONLY through the
  bridge (`POST /upload`, one chunk <= 64 MB per call, host-verified to
  `open-upload.tiktokapis.com`); larger media is out of scope for the
  loopback bridge.
- The official API cannot apply native TikTok sounds/effects to direct
  posts — use the Creator's Draft (upload-as-draft) flow in the app for
  that.
- Social actions (`tt_like` & co.) ride TikTok's `data-e2e` UI hooks —
  the best stable anchor there is. When TikTok renames them, the action
  returns `SELECTOR_NOT_FOUND` honestly instead of pretending success;
  no scraping recipe is hardcoded beyond those hooks.
- TikTok moderates content AFTER publishing: `PUBLISH_COMPLETE` does not
  guarantee the post stays visible. The connector surfaces statuses, not
  verdicts.
