# linkedin-connector (LinkedIn for TarelGo AIA)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

LinkedIn via the official versioned REST API for the connector family:
member and **organization (B2B page)** posts, profile/organization reads,
comments, share statistics, the full 60-day token lifecycle and
fail-closed `X-LinkedIn-Signature` webhooks — with the same per-account
transport switch every connector in the pack uses:

- **direct** — plain HTTPS to `api.linkedin.com` through `ctx.http`
  (bearer token + pinned `LinkedIn-Version` header; one trusted account —
  pools belong in dolphin).
- **dolphin** — the same operations routed through the local bridge
  sidecar (`bridge/`, port 8086): the call goes out THROUGH THAT
  PROFILE'S PROXY (IP consistency is the whole point of browser
  isolation), the bridge carries the `registerUpload` + binary PUT image
  seam the kernel transport cannot, and can drive linkedin.com pages over
  CDP.

Both transports implement the same connect / execute / disconnect seam —
callers never learn which mode is in play.

![linkedin-connector — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/linkedin-connector.png)

---

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `api.linkedin.com`, `127.0.0.1`, `localhost` | hosts are FIXED — a prompt-injected tree cannot aim tokens anywhere else |
| `secrets` | `li_accounts_json`, `li_tasks_json`, `li_bridge_token` | Fernet-encrypted account pool, per-event task map, bridge shared secret |
| `fs` | yes | token cache + `state.db` + `events.jsonl` + `audit.jsonl` in the fs jail |
| `ingest` | yes | LinkedIn event webhooks, verified fail-closed before anything runs |
| `tasks` | yes | webhook events trigger REAL kernel tasks via `li_tasks_json` |

## Quick start (10 minutes)

1. Copy the folder into `AIA_PLUGINS_DIR`, Admin panel → Plugins →
   **Rescan** → **Enable** `linkedin-connector`.
2. Create a LinkedIn app, request the products your flows need
   (Share on LinkedIn, Community Management for organization pages,
   Sign In with LinkedIn using OpenID Connect), add a redirect URL and a
   webhook URL, then run the OAuth 2.0 3-legged flow for your member —
   copy `access_token`, `refresh_token`, `client_id`, `client_secret`
   into the `li_accounts_json` secret:
   ```json
   {
     "main": {
       "access_token": "AQX...",
       "refresh_token": "AQR...",
       "client_id": "77xxxxxxx",
       "client_secret": "*****",
       "member_urn": "urn:li:person:abc123",
       "connection_mode": "direct",
       "app_secret": ""
     }
   }
   ```
   `member_urn` and `app_secret` are optional (webhooks use the app
   secret when present). `connection_mode` is PER ACCOUNT — `dolphin`
   accounts also need `profile_id` (a Dolphin Anty binding, namespace
   `linkedin`).
3. Run `li_accounts` — the pool card must show the flags green and the
   `token_expires_at=` marker with a real date (the refresh cache warms
   on the first call).
4. Post something small with HITL in front:
   ```json
   [{"act": "wait_approval", "params": {"prompt": "Post to LinkedIn?"}},
    {"act": "li_post", "params": {"account": "main",
            "text": "First post from the pride"}}]
   ```

## Token lifecycle (automatic)

Member access tokens live **60 days**, refresh tokens **365 days**. The
connector keeps the absolute expiry in the fs-jail cache, auto-refreshes
inside a 6-hour margin, and on a 401 performs ONE forced refresh + retry
(a 401 after a fresh token is something else — it refuses with the
platform's words). `token_expires_at=YYYY-MM-DDTHH:MM:SSZ` rides every
pool card so `connector-guard` 1.1 can raise `token_expiry` alerts inside
its horizon. `li_refresh_token` forces a refresh on demand.

## Guards (local, configurable)

The real ceiling is the product approved on YOUR LinkedIn app — LinkedIn
publishes no general number, so the connector's guards are honest knobs,
not invented constants:

| Config | Default | Guards |
|---|---|---|
| `li_post_per_day` | 25 | `li_post`, `li_post_org`, `li_post_delete` per account per local day |
| `li_comment_per_hour` | 20 | comments per account per hour |

Exhausted → `RATE_BUDGET_EXCEEDED` before LinkedIn refuses. Platform
throttles surface VERBATIM; WRITES never auto-retry (a blind retry would
double-post). Tune both to your app's approved product limits.

## Actions

| Action | Params | What it does |
|---|---|---|
| `li_post` | `account?`, `text`, `link?`, `image_asset?`/`image_path?`, `visibility?` | member post (commentary + optional link or image; image needs the bridge `registerUpload` + binary PUT — direct mode refuses `IMAGE_UPLOAD_REQUIRES_BRIDGE` with the exact start command); emits `custom.linkedin.post` |
| `li_post_org` | `account?`, `org_urn`, `text`, ... | post AS an organization you administer (B2B pages) |
| `li_post_delete` | `post_urn`, `account?` | delete one post by URN |
| `li_organizations` | `account?` | organizations the member administers into `{li.organizations}` |
| `li_read_profile` | `account?` | `/rest/people/(id=~)` into `{li.profile}` |
| `li_read_posts` | `account?`, `author_urn?`, `limit?` | member or organization posts into `{li.posts}` |
| `li_read_comments` | `post_urn`, `limit?`, `account?` | comments of one post into `{li.comments}` |
| `li_comment` | `post_urn`, `text`, `account?` | comment on one post; hourly-guarded |
| `li_metrics` | `post_urn?`/`org_urn?`, `account?` | share statistics verbatim from LinkedIn; a denied product surfaces `ACCESS_DENIED` — no fake zeros |
| `li_refresh_token` | `account?` | force the refresh_token grant now |
| `li_accounts` | — | pool status — flags only, tokens never shown, `token_expires_at=` marker included |
| `li_events_tail` | `n?` | recent canonical webhook events from the journal into `{li.events}` |

## Webhooks (fail-closed)

LinkedIn event webhooks arrive through the kernel ingest door. Every
delivery is verified against the account `app_secret`
(`X-LinkedIn-Signature` = HMAC-SHA256 of the raw body):

- no secret configured → refused + `custom.linkedin.webhook.rejected_no_secret`;
- bad or missing signature → refused + `custom.linkedin.webhook.rejected_bad_hmac`.

Accepted deliveries are parsed into canonical AgentEvents (unknown
payloads are journalled as `unknown` WITHOUT crashing), journalled,
emitted as `custom.linkedin.event` and — when the event type matches the
`li_tasks_json` secret — trigger REAL kernel tasks for the agent in
`li_webhook_agent_id`. Hourly cap (`li_webhook_max_per_hour`) and a 1-hour
body-hash dedupe close the loop.

## Dolphin mode + the bridge

Run the sidecar on the machine that hosts Dolphin Anty:

```bash
pip install -r bridge/requirements-bridge.txt
TARELGO_BRIDGE_TOKEN=<random> \
TARELGO_BRIDGE_INGEST_URL=https://<aia-host>/ingest/linkedin-connector?key=<key> \
python bridge/main.py serve --host 127.0.0.1 --port 8086
```

The bridge gives dolphin-mode accounts three things the kernel cannot:
proxy-aware `api.linkedin.com` calls (the profile's proxy is resolved from
Dolphin Anty at call time), the `registerUpload` + binary PUT image seam,
and CDP page jobs whose origin allowlist is linkedin.com only. Bind the
account to a profile once:

```json
{"act": "dolphin_ensure_account_profile",
 "params": {"namespace": "linkedin", "account_id": "main",
            "profile_id": 12345}}
```

## The intended Trail (a guarded B2B drop)

```json
{"act": "li_organizations"}
{"act": "mh_sign", "params": {"name": "weekly-banner", "ttl_minutes": 60}}
{"act": "wait_approval", "params": {"prompt": "Publish the weekly B2B post?"}}
{"act": "li_post_org",
 "params": {"org_urn": "{li.organizations[0].urn}",
            "text": "{text}", "link": "{mh.url}"}}
```

Compose the asset through `media-asset-hub`, sign the URL, get one human
approval, post as the page — the scheduler can pace the whole drop instead
(`sched_enqueue {platform: "linkedin", action: "li_post_org", ...}`).

## Security notes

- Tokens live only in the Fernet-encrypted `li_accounts_json` secret plus
  the fs-jail refresh cache; scrubbed from every error, log and journal line.
- Hosts are fixed to `api.linkedin.com` — a prompt-injected tree cannot aim
  tokens anywhere else.
- Webhook verification is fail-closed: no secret, no accept. Unknown
  payloads never crash the connector.
- Every state-changing operation is audited, stamped
  `tarelgo:linkedin-connector:v1` in `audit.jsonl` (append-only).
- The plugin is stdlib-only and ships disabled (`default_on: false`).

## Part of the connector wave

- Wave 1 — `facebook-connector`, `dolphin-connector` (`1.3.3-fbdolphin`)
- Wave 2 — `instagram-connector`, `tiktok-connector`, `reels-connector`,
  `dolphin-connector` 1.1.0 (`1.4.0-igtkreels`)
- Wave 3 — `connector-guard`, `connector-scheduler` (`1.5.0-guardsched`)
- Wave 4 — `youtube-connector`, `threads-connector`, `x-connector`,
  `pinterest-connector`, `linkedin-connector` (this plugin),
  `media-asset-hub` and `account-warming` — you are here.
