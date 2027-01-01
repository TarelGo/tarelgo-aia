# facebook-connector (Facebook Connector for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Publishes, reads and replies on Facebook through **Graph API v27.0** with a
**per-account transport switch**:

- `direct` — plain HTTPS to `graph.facebook.com` from AIA itself. Minimal
  overhead, zero local components. Intended for ONE trusted personal account.
- `dolphin` — the same Graph operations routed through the account's
  **Dolphin Anty browser profile**: the local bridge sidecar resolves the
  profile's proxy at call time and performs the request THROUGH IT, so the
  IP Facebook sees stays the profile's IP. Built for pools of accounts that
  must never share a fingerprint, proxy or cookie jar.

Both transports implement the same contract — connect / execute / disconnect
— so trees and run variables never learn which mode is in play. Switching a
single account is one JSON field in the account pool.

Inbound side: Facebook webhooks arrive on the kernel's `/ingest/facebook-connector`
door, are verified **fail-closed** against the account's `app_secret`
(`X-Hub-Signature-256`), parsed into a canonical **AgentEvent** schema
(unknown payloads become `type: "unknown"` without crashing anything) and
can trigger REAL kernel tasks per event type.

![facebook-connector — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/facebook-connector.png)

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `graph.facebook.com`, `upload.facebook.com` | the fixed Graph hosts (direct mode; a prompt-injected tree cannot aim the tokens anywhere else) |
| `network` | `127.0.0.1`, `localhost` | the local bridge sidecar (dolphin mode) |
| `secrets` | `fb_accounts_json` | the whole account pool, Fernet-encrypted at rest |
| `secrets` | `fb_tasks_json` | optional per-event tree map (webhook -> task) |
| `secrets` | `fb_bridge_token` | shared secret for the bridge (dolphin mode) |
| `fs` | yes | event journal + dedupe/state under `data/plugins/facebook-connector/` |
| `ingest` | yes | receives Facebook webhook deliveries (Plugin API 1.4) |
| `tasks` | yes | webhook events can submit REAL kernel tasks |

No proxy passwords are ever stored here: in dolphin mode they live in the
Dolphin Anty profile config (where they belong) and are resolved by the
bridge at call time.

## The account pool — `fb_accounts_json` secret

```json
{
  "main": {
    "connection_mode": "direct",
    "access_token": "EAAB…long-lived page token…",
    "page_id": "1234567890",
    "app_secret": "abc123def456…",
    "profile_id": ""
  },
  "pool-1": {
    "connection_mode": "dolphin",
    "access_token": "EAAB…",
    "page_id": "9876543210",
    "app_secret": "abc123def456…",
    "profile_id": "42"
  }
}
```

| Field | Meaning |
|---|---|
| `connection_mode` | `direct` or `dolphin` (per account — the pool can mix modes) |
| `access_token` | a **page access token** (recommended) or user token; Fernet-encrypted, scrubbed from every log |
| `page_id` | the page this account posts to; also matches webhook entries for attribution |
| `app_secret` | the Meta app secret — used ONLY to verify webhook signatures (fail-closed: no secret configured = deliveries refused) |
| `profile_id` | Dolphin Anty profile id — REQUIRED for dolphin mode (see the `dolphin-connector` plugin) |

The first account in the JSON is the default when an action omits `account`.

## The built-in direct-mode rule (anti-blunder validation)

Mass work without browser isolation gets accounts blocked — that is exactly
what the TZ calls out. The connector therefore enforces:

- `direct_accounts_limit` (default **1**): how many accounts may run in
  direct mode;
- over the limit, `direct_mode_policy` decides: **`refuse`** (default,
  fail-closed — the action fails with `DIRECT_MODE_LIMIT` and a hint to
  switch the pool to `connection_mode=dolphin`) or **`warn`** (explicit
  admin decision; the action proceeds and every such call is marked risky
  in the journal and event bell).

## Setup — direct mode (one personal account)

1. **Meta App**: developers.facebook.com → Create App (type *Business*).
   Note the **App Secret** (App settings → Basic).
2. **Token**: Graph API Explorer → select your app → generate a **user
   token** with `pages_show_list`, `pages_manage_posts`,
   `pages_read_engagement`, `pages_manage_engagement` (add
   `pages_messaging` for Messenger replies) → Exchange for a **long-lived
   token** → `GET /me/accounts` returns the **long-lived page token**
   (page tokens do not expire). Paste it into `access_token`.
3. Fill `fb_accounts_json` as above, press Save.
4. Optionally set `app_secret` now if you plan to receive webhooks.

## Setup — dolphin mode (a pool of accounts)

1. Install and enable the **`dolphin-connector`** plugin; make sure the
   Dolphin Anty desktop app is running and authorized on the machine
   (automation needs a paid Anty plan — Starter or higher).
2. For every Facebook account either create a Dolphin profile and put its
   id into `profile_id`, or let `dolphin_ensure_account_profile` do the
   1:1 binding for you.
3. Start the **bridge sidecar** on the machine that hosts Dolphin Anty:

   ```bash
   cd plugins/facebook-connector/bridge
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_TOKEN=<random shared secret> \
   TARELGO_DOLPHIN_TOKEN=<dolphin api token> \
     python main.py serve --host 127.0.0.1 --port 8078
   ```

   The plugin talks to it at loopback (`bridge_url` config, default
   `http://127.0.0.1:8078`); put the same shared secret into the
   `fb_bridge_token` secret. If AIA and Dolphin Anty live on different
   machines, tunnel the bridge to the AIA host's loopback (e.g.
   `ssh -L 8078:127.0.0.1:8078 dolphin-host`) — the plugin only ever calls
   loopback, by design.

## Webhooks (comments / messages / mentions IN)

The kernel ingest door is POST-only, but Meta verifies a callback URL with
a one-time **GET** `hub.challenge` handshake — the bridge answers it:

1. Bridge env: `TARELGO_BRIDGE_VERIFY_TOKEN=<random>` and
   `TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/facebook-connector?key=<key>`
   (the full URL with the per-plugin key is shown on the Plugins page the
   moment ingest is declared).
2. Meta App dashboard → Webhooks → object **Page** → callback URL
   `https://<bridge-host>/webhook/facebook`, verify token =
   `TARELGO_BRIDGE_VERIFY_TOKEN`; subscribe to `feed`, `messages`,
   `mentions`. If the bridge is not public, expose it through your nginx
   next to AIA (the whatsapp-adapter README documents the same one-line
   location block).
3. Every forwarded delivery is verified against the account's
   `app_secret`. Missing secret or bad signature → refused (401-style) +
   audited (`custom.facebook.webhook.rejected_no_secret` /
   `custom.facebook.webhook.rejected_bad_hmac`). Facebook retries refused
   deliveries, so a transient outage never eats an event silently.

Canonical events land in the fs-jailed journal (`events.jsonl`) and on the
event bus; `fb_events_tail` reads them back into trees. Per-event task
routing lives in the `fb_tasks_json` secret:

```json
{
  "comment.created": {
    "agent_id": 3,
    "task_name": "FB comment patrol",
    "tree": {"act": "log_event", "params": {"message":
      "FB comment from {{event_actor}}: {{event_text}} ({{event_target}})"}}
  }
}
```

Placeholders: `{{event_json}}`, `{{event_type}}`, `{{event_text}}`,
`{{event_actor}}`, `{{event_target}}`, `{{account_id}}`. A `"*"` key
matches every type. Agent id falls back to the `webhook_agent_id` config.

Canonical AgentEvent types produced: `comment.created` / `comment.updated`
/ `comment.removed`, `post.created`, `reaction.added` / `reaction.removed`,
`share.created`, `mention.created`, `message.received` / `message.echo`,
`unknown` (anything Meta invents later — journaled, never fatal).

## Actions

| Action | Params | Result |
|---|---|---|
| `fb_post` | `text` (`{text}` = run draft), `link?`, `image_url?`, `target_id?`, `account?` | feed post or photo-with-caption; `{fb.post}` = `{id, permalink, account, target}` |
| `fb_read_feed` | `target_id?`, `limit?≤50`, `account?` | `{fb.feed}` rows (id, message, permalink, time, from) |
| `fb_read_comments` | `post_id`, `limit?≤100`, `account?` | `{fb.comments}` |
| `fb_reply` | `comment_id`, `message`, `account?` | reply id |
| `fb_send_message` | `recipient_id`, `text`, `account?` | Messenger send from the page (`pages_messaging`) |
| `fb_metrics` | `post_id`, `metrics?`, `account?` | `{fb.metrics}` insights (impressions / clicks / reactions by default) |
| `fb_accounts` | — | pool status: per-account mode, flags, bridge health, direct-limit state; tokens NEVER shown |
| `fb_events_tail` | `n?` | recent canonical webhook events |

## Tree recipes

```json
{"act": "fb_post", "params": {"account": "main",
        "text": "New drop: {text}", "link": "https://example.io/launch"}}
```

```json
{"act": "fb_read_comments", "params": {"post_id": "{fb.post.id}"}}
```

```json
{"act": "wait_approval", "params": {"prompt": "Publish to Facebook?",
         "via": "telegram"}}
```

> **Tip (HITL):** Facebook has no drafts — put `wait_approval` right
> before `fb_post` and let a human verdict be the publish gate.

## Rate limits, honesty, security

- Graph throttles (error codes 4 / 17 / 32 / 613) get an exponential
  backoff (1→2→4→8 s) on **reads**; a **write** refuses loudly on the
  first hit — a blind publish retry would double-post, and the connector
  never risks that.
- Every refusal is a structured code a tree can branch on:
  `BAD_CONFIG`, `DIRECT_MODE_LIMIT`, `DOLPHIN_UNAVAILABLE` (+ hint),
  `PROFILE_NOT_FOUND` (via the bridge), plus the Graph error text itself —
  all scrubbed of tokens and secrets first.
- Tokens and app secrets live only in the Fernet store; `_scrub()` runs
  on every error path; `fb_accounts` shows flags, never values.
- The bridge keeps proxy credentials inside the Dolphin profile config
  and its own process; nothing proxy-related is ever journalled.

## Honest limits

- Photo publishing uses a **publicly reachable `image_url`** (URL-based
  upload); raw multipart binary upload is not possible through the kernel
  transport and is not faked.
- Archiving profiles, streaming uploads and Instagram-object webhooks are
  out of scope for v1.0.0 — refused with a clear message instead of being
  half-implemented.
- CDP page jobs (`bridge` `POST /page`) are a generic primitive with a
  facebook.com-only origin allowlist; the reliable publish path is Graph
  (proxied through the profile) — UI scraping recipes change with every
  Facebook redesign and are deliberately not hardcoded here.
