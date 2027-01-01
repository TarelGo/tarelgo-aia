# x-connector (X / Twitter Connector for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Reads, posts, replies, likes, follows and uploads media on **X (Twitter)**
through the **official OAuth 2.0 APIs** with a **per-account engine
switch**:

- `direct` / `api` — plain HTTPS from AIA itself to `api.x.com` (API v2).
  What the account may do is decided by the **OAuth scopes** the app was
  authorized with: an action whose scope the account does not carry
  refuses with `ACTION_SCOPE_MISSING` — success is never faked. Binary
  media uploads do NOT run here (the kernel transport carries text
  only): `x_media_upload` refuses with `MEDIA_UPLOAD_REQUIRES_BRIDGE` +
  the exact bridge start command.
- `dolphin` — the same operations routed through the account's
  **Dolphin Anty browser profile**: the local bridge sidecar resolves
  the profile's proxy at call time and performs the request THROUGH IT
  (IP consistency). Proxied API calls, the binary media APPEND and CDP
  page jobs over `x.com`/`twitter.com` all live here — for pools that
  must never share a fingerprint, proxy or cookie jar.

Both engines implement the same connect / execute / disconnect contract
— trails never learn which mode is in play. **Not this plugin's
names:** `x_post` belongs to `x-publisher`, `x_comment` to `x-commenter`
— not redeclared here (duplicate actions cannot be enabled together);
this set is collision-free.

![x-connector — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/x-connector.png)

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `api.x.com` | OAuth 2.0 token endpoint + API v2 (tweets, users, likes, follows) |
| `network` | `api.twitter.com` | legacy alias of the same API family (media metadata, alt text) |
| `network` | `upload.twitter.com` | v1.1 chunked media host (INIT / APPEND / FINALIZE; the bridge APPENDs the bytes) |
| `network` | `127.0.0.1`, `localhost` | the local bridge sidecar (dolphin engine + media binary seam) |
| `secrets` | `x_accounts_json` | the whole account pool, Fernet-encrypted at rest |
| `secrets` | `x_tasks_json` | optional per-event tree map (webhook -> task) |
| `secrets` | `x_bridge_token` | shared secret for the bridge |
| `fs` | yes | event journal, budgets, token cache, audit trail under `data/plugins/x-connector/` |
| `ingest` | yes | receives Account Activity deliveries (fail-closed; enterprise-only product) |
| `tasks` | yes | webhook events can submit REAL kernel tasks |

No proxy passwords are ever stored here: in dolphin mode they live in
the Dolphin Anty profile config, resolved by the bridge at call time.

## Quick start (direct / api engine)

1. **Developer portal**: developer.x.com -> Project + App. Enable
   **OAuth 2.0** with *Authorization Code with PKCE*, set a callback URL,
   note the **Client ID / Client Secret**, request the scopes you need
   (`tweet.read`, `tweet.write`, `users.read`, `like.write`,
   `follows.write`, `offline.access` — the last one enables offline
   refresh).
2. **Authorize once** (PKCE, below) and paste both tokens into
   `x_accounts_json`; actions whose scope you did not request refuse
   loudly instead of failing mysteriously.

## The account pool — `x_accounts_json` secret

```json
{
  "main": {
    "connection_mode": "direct",
    "access_token": "VTJG…OAuth 2.0 access token…",
    "refresh_token": "…PKCE refresh token…",
    "client_id": "your-oauth2-client-id",
    "client_secret": "your-oauth2-client-secret",
    "user_id": "1234567890123456789",
    "username": "myhandle",
    "scopes": "tweet.read tweet.write users.read like.write follows.write offline.access",
    "app_secret": "",
    "profile_id": ""
  }
}
```

| Field | Meaning |
|---|---|
| `connection_mode` | `direct` (alias: `api`) or `dolphin` — per account; the pool can mix modes |
| `access_token` / `refresh_token` | the OAuth 2.0 user-context pair; Fernet-encrypted, scrubbed from every log |
| `client_id` / `client_secret` | OAuth 2.0 credentials for the offline refresh (Basic auth with the secret; `client_id`-in-body for public PKCE clients) |
| `user_id` / `username` | numeric id + handle — webhook attribution; `user_id` is auto-resolved via `GET /2/users/me` and cached in the fs jail |
| `scopes` | OPTIONAL: space-separated scopes the token was granted. Declared -> pre-flight refusals (`ACTION_SCOPE_MISSING` before any request); empty -> the API's own 403 maps to the same code |
| `app_secret` | webhook-ONLY: verifies `X-Twitter-Webhooks-Signature`. Leave empty unless you enable Account Activity |
| `profile_id` | Dolphin Anty profile id — REQUIRED for dolphin mode (see `dolphin-connector`, namespace `x`) |

The first account in the JSON is the default when `account` is omitted.

## OAuth 2.0 PKCE + the auto-refresh ladder

Access tokens on X are **short-lived** — the response's `expires_in` is
the truth (about 2 hours). The connector caches the freshest token +
`expires_in` in the fs-jail refresh cache (SQLite, WAL), tracking
`token_expires_at` (the pool summary and `{x.accounts}` embed the exact
`token_expires_at=YYYY-MM-DDTHH:MM:SSZ` marker connector-guard 1.1
parses for expiry-horizon alerts); **auto-refreshes**
(`POST /2/oauth2/token`, `grant_type=refresh_token`) inside a 10-minute
expiry margin; and does **ONE forced refresh + one retry** on a 401 —
a patrol trail never dies of an expired token. A refused refresh fails
with `TOKEN_REFRESH_FAILED`; X rotates the refresh token on each
refresh and the NEW one is kept in the fs-jail cache.

One-time authorization (PKCE), per account:

1. Make a `code_verifier` (e.g. `secrets.token_urlsafe(48)`) and its
   S256 `code_challenge` (`base64.urlsafe_b64encode(sha256(verifier))`,
   `=` stripped).
2. Open the authorize URL with `response_type=code`, your `client_id`,
   `redirect_uri`, the scope list, a random `state`, the
   `code_challenge` and `code_challenge_method=S256`
   (`https://x.com/i/oauth2/authorize?...`).
3. Exchange the redirect's `?code=...` at `POST /2/oauth2/token` with
   `grant_type=authorization_code`, your `code_verifier`, `client_id`
   and `redirect_uri` (Basic auth with the client secret); paste
   `access_token` + `refresh_token` into `x_accounts_json`.

## The two engines for the social actions

| Action | `api` engine | `dolphin` engine |
|---|---|---|
| `x_publish` / `x_reply` | `POST /2/tweets` (+ `reply.in_reply_to_tweet_id`, `media.media_ids`) | CDP compose box on `x.com/compose/post` / the status page (`data-testid` anchors) |
| `x_delete_post` | `DELETE /2/tweets/:id` | caret menu + confirmation sheet |
| `x_like` / `x_unlike` | `POST /2/users/:id/likes` / `DELETE …/likes/:tweet_id` | `data-testid="like"` / `"unlike"` anchor |
| `x_retweet` / `x_unretweet` | `POST /2/users/:id/retweets` / `DELETE …/retweets/:tweet_id` | retweet anchor + `retweetConfirm` |
| `x_follow` / `x_unfollow` | `POST /2/users/:id/following` / `DELETE …/following/:id` | profile page anchors + confirm sheet |
| `x_read_user` / `x_read_mentions` / `x_metrics` | API always | API too, proxied through the profile |
| `x_media_upload` | refused (`MEDIA_UPLOAD_REQUIRES_BRIDGE`) | API commands + binary APPEND through the bridge |

Refusal matrix — what you see when the engine or the app cannot do it:

| Code | Trigger |
|---|---|
| `ACTION_SCOPE_MISSING` | an **api**-engine action whose OAuth scope the account does not carry (pre-flight vs the declared `scopes`, or the API's own 403 mapped to the same code); re-authorize with the wider scope or upgrade the tier |
| `ACTION_REQUIRES_DOLPHIN` | the account's `connection_mode` is neither `api`/`direct` nor `dolphin` — no valid engine for a social action |
| `SELECTOR_NOT_FOUND` | a dolphin CDP recipe's `data-testid` anchor is gone (X ships UI changes constantly) — the connector refuses to fake success |
| `MEDIA_UPLOAD_REQUIRES_BRIDGE` | a media upload on an api-engine account (+ the exact bridge start command) |
| `DOLPHIN_UNAVAILABLE` | bridge down / token wrong / Anty profile not found (+ the exact start command) |
| `DIRECT_MODE_LIMIT` | too many api-engine accounts (`x_direct_accounts_limit`, policy `refuse`/`warn`) |

## Tier honesty — local budget guards

X does **not** publish one stable numeric ceiling: caps differ per tier
and change over time, so the guards here are **local and configurable**
and never claimed as official numbers: `x_post_per_24h` (default 50,
rolling 24 h post budget), `x_monthly_posts` (default 450, calendar
month), `x_read_per_15m` (default 60, reads AND social interactions).
Exhausted budget -> `RATE_BUDGET_EXCEEDED` naming the config key.

**The developer portal is the source of truth** — set these to YOUR
tier's numbers; the connector only stops a trail BEFORE X does, and a
refused write never consumes the budget guess twice (posts are counted
on the ACTUAL accepted response only). A platform 429 on a WRITE is
refused loudly (`RATE_LIMITED_WRITE`) with the body and the
`x-rate-limit-*` headers surfaced structured — **never auto-retried**:
a blind publish retry is a double-post.

## Actions

| Action | Params | Result |
|---|---|---|
| `x_publish` | `text` (280 weighted chars; `{text}` carries the run draft), `media_media_ids?` (JSON list from `x_media_upload`), `account?` | `{x.post}` = `{tweet_id, url, text, reply_to, account}` |
| `x_reply` | `text`, `in_reply_to_tweet_id`, `account?` | reply tweet id + URL |
| `x_media_upload` | `media_url` (public https) or `content_base64` (single chunk <= 5 MB), `media_type?`, `category?`, `alt_text?`, `account?` | chunked INIT/APPEND/FINALIZE -> `{x.media}`; the binary APPEND rides the bridge — api mode refuses `MEDIA_UPLOAD_REQUIRES_BRIDGE` |
| `x_delete_post` | `tweet_id`, `account?` | `{deleted: true}` |
| `x_like` / `x_unlike` | `tweet_id`, `account?` | like toggled (needs `like.write`) |
| `x_retweet` / `x_unretweet` | `tweet_id`, `account?` | retweet toggled (needs `tweet.write`) |
| `x_follow` / `x_unfollow` | `target_user_id` or `target_username`, `account?` | follow toggled (needs `follows.write`) |
| `x_read_user` | `fields?`, `account?` | `{x.user}` profile + public metrics |
| `x_read_mentions` | `max_results?<=100`, `fields?`, `account?` | `{x.mentions}` |
| `x_metrics` | `tweet_id`, `fields?`, `account?` | `{x.metrics}` public metrics |
| `x_refresh_token` | `account?` | force a refresh now; new expiry cached |
| `x_accounts` | — | pool status: mode, scopes, flags, bridge health, `token_expires_at=…` markers; tokens NEVER shown |
| `x_events_tail` | `n?` | recent canonical webhook events from the journal |

## Events

| Event | When |
|---|---|
| `custom.x.post` | a publish/reply was accepted |
| `custom.x.event` | verified webhook delivery parsed into canonical AgentEvents |
| `custom.x.webhook.rejected_no_secret` | delivery refused: no `app_secret` configured |
| `custom.x.webhook.rejected_bad_hmac` | delivery refused: bad/missing `X-Twitter-Webhooks-Signature` |
| `custom.x.refused` | `DIRECT_MODE_LIMIT`, `ACTION_SCOPE_MISSING`, `ACTION_REQUIRES_DOLPHIN` |

## Webhooks — the honest section

The **Account Activity API** is an **enterprise-only product**: most
users will never enable it, and that is expected. The door stays up
anyway — and **fail-closed**. The bridge answers the one-time **CRC GET
challenge** (`GET /webhook/x?crc_token=...` ->
`{"response_token": "sha256=<base64 HMAC-SHA256(app_secret, crc_token)>"}`)
using `TARELGO_X_WEBHOOK_SECRET`; without the secret the challenge is
refused (503), never guessed. Every forwarded delivery is verified
against the account's `app_secret` (`X-Twitter-Webhooks-Signature` =
base64 HMAC-SHA256 of the raw body): missing secret ->
`rejected_no_secret`, bad signature -> `rejected_bad_hmac` — 401-style
refusals X retries, so a transient outage never eats an event silently.
Payloads parse into canonical AgentEvents (`post.created`,
`reply.created`, `reaction.added`, `follow.created`, `message.received`,
`unknown` for anything X invents later — journalled, never fatal), with
body-hash dedupe (1 h) + the `x_webhook_max_per_hour` cap. Per-event
task routing lives in the `x_tasks_json` secret:

```json
{"reply.created": {"agent_id": 3, "task_name": "X mention patrol", "tree": {"act": "log_event", "params": {"message": "Reply by {{event_actor}}: {{event_text}}"}}}}
```

Placeholders: `{{event_json}}`, `{{event_type}}`, `{{event_text}}`,
`{{event_actor}}`, `{{event_target}}`, `{{account_id}}`. A `"*"` key
matches every type; the agent id falls back to `x_webhook_agent_id`.

## Dolphin mode — running the bridge

1. Enable the **`dolphin-connector`** plugin; Dolphin Anty must be
   running and authorized (automation needs a paid Anty plan). Set every
   pool account's `profile_id`, or let `dolphin_ensure_account_profile`
   with `namespace: "x"` bind it 1:1.
2. Start the **bridge sidecar** on the machine that hosts Dolphin Anty:

   ```bash
   cd plugins/x-connector/bridge
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_TOKEN=<random shared secret> \
   TARELGO_X_WEBHOOK_SECRET=<account app_secret, webhooks only> \
   TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/x-connector?key=<key> \
   TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
     python main.py serve --host 127.0.0.1 --port 8084
   ```

   The plugin talks to it at loopback (`x_bridge_url`, default
   `http://127.0.0.1:8084`); put the same shared secret into
   `x_bridge_token`. Different machines? Tunnel to the AIA host's
   loopback (`ssh -L 8084:127.0.0.1:8084 dolphin-host`). Routes:
   `POST /api`, `POST /upload` (binary media seam: probe / append_b64 /
   append_url), `GET/POST /webhook/x` (CRC handshake + signed
   forwarding), `POST /page` (CDP jobs, x.com/twitter.com origins only).

## Trail examples

```json
{"act": "x_media_upload", "params": {"account": "main", "media_url": "https://cdn.example.io/launch.mp4", "media_type": "video/mp4", "category": "tweet_video"}}
{"act": "x_publish", "params": {"account": "main", "text": "New drop: {text} {utm.link}", "media_media_ids": ["{x.media.media_id}"]}}
```

> **Tip (HITL):** X has no drafts — a post is public the second the API
> accepts it; put `wait_approval` right before `x_publish`.
> `x_read_per_15m` paces likes/follows so a trail never machine-guns
> the account.

## Security notes

- Tokens, refresh tokens, client secrets and the webhook app secret live
  only in the Fernet store + the fs-jailed refresh cache; `_scrub()` runs
  on every error, log, journal line and summary; `x_accounts` shows
  flags, never values. Every state-changing op appends one JSONL line
  stamped `tarelgo:x-connector:v1` to `audit.jsonl`.
- Hosts are FIXED (`api.x.com`, `api.twitter.com`, `upload.twitter.com`
  in the plugin; the same three behind the bridge's host allowlist) — a
  prompt-injected tree cannot aim tokens anywhere else. Proxy
  credentials stay inside the Dolphin profile config and the bridge
  process; media_url fetches are https-only and refuse private/loopback/
  reserved targets; APPEND bytes only ever go to the fixed
  `upload.twitter.com`; CDP jobs are locked to x.com/twitter.com origins.
  Writes are never auto-retried on 429; reads back off 1 -> 2 -> 4 -> 8 s,
  then surface the platform's answer verbatim.

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector`
  (`1.4.0-igtkreels`)
- Wave 3 — `connector-scheduler`, `connector-guard` — the pacing ladder
  and the fleet watchdog (`1.5.0-guardsched`)
- Wave 4 — `youtube-connector`, `threads-connector`, `x-connector`
  (this plugin), `pinterest-connector`, `linkedin-connector`,
  `media-asset-hub`, `account-warming` + guard/scheduler 1.1.0
  (`1.6.0-wave4`)
