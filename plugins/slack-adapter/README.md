# slack-adapter

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo AIA adapter for Slack** — the HITL channel for self-hosted teams
that already live in Slack. Free community plugin, ships disabled.

Part of the TarelGo adapter family (`max-adapter`, `whatsapp-adapter`,
`wechat-adapter`) and implements the same kernel transport contract:

| Kernel contract | Action | What it does |
|---|---|---|
| `message.send` | `slack_send` | Post text (+ optional Block Kit blocks) into a channel. Without a bot token it falls back to the Incoming Webhook (plain text only). |
| `hitl.request` | `slack_hitl` | Create a standalone kernel approval and post it as a Block Kit card with **Approve** / **Reject** buttons. |
| `chat.read` | `slack_chat_read` | Read recent history of an **allowlisted** channel into `{slack.messages}` / `{slack.text}`. |

Pending `wait_approval` pauses are announced automatically (poller, every
5 s) as cards in the HITL channel. A click resolves the approval through the
kernel (`ctx.approval_resolve`) and the verdict is attributed to the journal
as **`tarelgo:slack:<user_id>`** — same family convention as
`tarelgo:max:<user_id>` and `tarelgo:whatsapp:<wa_id>`.

## Permissions

| Permission | Declared | Why |
|---|---|---|
| `network` | `api.slack.com`, `hooks.slack.com` | Bot API (`chat.postMessage`, `chat.update`, `conversations.history`) and Incoming Webhooks. Hard-coded hosts — a tree param cannot aim the adapter anywhere else. |
| `secrets` | `slack_bot_token`, `slack_app_token`, `slack_signing_secret`, `slack_incoming_webhook_url` | Fernet-encrypted at rest, decrypted at call time, scrubbed from every error string. |
| `fs` | yes | Private jail `data/plugins/slack-adapter/`: card state (`slack-cards.jsonl`), audit journal (`audit.jsonl`). |
| `approvals` | yes | `ctx.approvals_pending()` for announcing, `ctx.approval_resolve()` for verdicts. |

Events emitted (declared in `plugin.yaml`): `custom.tarelgo.slack.message_sent`,
`custom.tarelgo.slack.verdict`, `custom.tarelgo.slack.refused`,
`custom.tarelgo.slack.bad_signature`, `custom.tarelgo.slack.card_stale`.

## The verdict-first rule (why Slack timeouts cannot lose a verdict)

Every click goes through this exact order:

1. **Gates** — the click must come from the configured HITL channel and an
   allowlisted member id. Anything else is refused + audited
   (`custom.tarelgo.slack.refused`).
2. **State first** — the verdict intent is appended to the fs-jailed
   `slack-cards.jsonl` (`status: resolving`) *before any Slack call*.
3. **Kernel** — `ctx.approval_resolve(id, approved, by="tarelgo:slack:<uid>")`
   applies the verdict. The kernel serializes resolution, so two transports
   racing on the same approval cannot double-execute a tree.
4. **Card update** — only now `chat.update` strips the buttons and shows the
   verdict. If Slack is slow/down, the verdict is **already applied and
   durable**; the card row is marked `stale` and the reconciler (30 s cycle,
   up to 5 attempts) repairs it. Every failed update is audited
   (`custom.tarelgo.slack.card_stale`).

Silence never approves: unanswered approvals expire as REJECT in the kernel,
exactly like every other transport.

## Inbound transports (config `mode`)

### `socket` (default) — Slack Socket Mode, zero open ports

- Needs the official SDK once: `pip install slack-sdk` (pure Python). The
  receiving path refuses to start with a clear log line when it is missing —
  sending (cards via the bot token) still works.
- Secrets: `slack_app_token` (`xapp-…`, App-Level Token with `connections:write`)
  and `slack_bot_token` (`xoxb-…`, bot token with `chat:write`,
  `channels:history`, `groups:history`).
- No public URL, no nginx, no signature headers — the websocket itself is the
  authentication channel. Clicks arrive as `interactive` envelopes and go
  through the same gates as every other transport.

### `webhook` — localhost receiver behind your nginx

- The plugin runs a **localhost-only** HTTP receiver (`127.0.0.1`, default
  port `8791`, path `/slack/interactive`). Nothing is exposed directly.
- Put nginx in front and point Slack at it:

  ```nginx
  location /slack/interactive {
      proxy_pass http://127.0.0.1:8791;
      proxy_read_timeout 30s;
  }
  ```

- In Slack: **api.slack.com -> your app -> Interactivity & Shortcuts ->
  Interactivity: On -> Request URL** = `https://<your-domain>/slack/interactive`.
  Slack first sends an unsigned `url_verification` challenge (its design);
  the receiver echoes the challenge so the URL can be saved, and logs the
  handshake. After that EVERY delivery must carry
  `X-Slack-Signature` + `X-Slack-Request-Timestamp`, verified with
  `slack_signing_secret` (scheme v0, constant-time compare):

  | Condition | Answer | Audit |
  |---|---|---|
  | `slack_signing_secret` unset | `401` | `webhook.rejected` (receiver stays down without a secret — fail-closed) |
  | missing / wrong signature | `401` | `custom.tarelgo.slack.bad_signature` |
  | timestamp outside replay window (`sig_max_age_s`, default 300 s) | `403` | `custom.tarelgo.slack.bad_signature` |
  | valid | `200` fast ack, verdict on a worker thread | `hitl.verdict` |

- Secrets: `slack_bot_token` (cards + updates), `slack_signing_secret`
  (Start -> Basic Information -> App Credentials -> Signing Secret).

## Setup (5 minutes)

1. Create a Slack app at `api.slack.com/apps` -> **From scratch**, name it
   e.g. `TarelGo AIA`, install it into your workspace.
2. **OAuth & Permissions -> Bot Token Scopes**: `chat:write`,
   `channels:history` (public) and/or `groups:history` (private).
   Install -> copy the **Bot User OAuth Token** (`xoxb-…`).
3. **Interactivity & Shortcuts**: switch On. For `webhook` mode paste your
   Request URL (nginx snippet above); for `socket` mode enable
   **Socket Mode** and create an **App-Level Token** (`xapp-…`,
   `connections:write` scope).
4. Invite the bot into the channel that should host verdicts
   (`/invite @TarelGo AIA`), then copy its **channel id**
   (`View channel details -> Copy channel id`, e.g. `C0123456789`).
5. On the AIA **Plugins** page enable `slack-adapter` and fill in:
   - secret `slack_bot_token` (+ `slack_app_token` for socket mode,
     + `slack_signing_secret` for webhook mode);
   - config `mode` = `socket` (recommended) or `webhook`;
   - config `slack_hitl_channel_id` = your channel id;
   - config `slack_admin_user_ids` = member ids allowed to verdict
     (profile -> three dots -> **Copy member ID**).
6. Press **Rescan**, enable, send a test: run any tree that pauses on
   `wait_approval` — the card lands in Slack within seconds.

## Tree recipes

```json
{"act": "slack_send", "params": {"channel_id": "C0123456789",
        "text": "nightly digest: {text}"}}
{"act": "slack_hitl", "params": {"prompt": "Deploy v1.3.1 to prod?", "ttl_hours": 12}}
{"act": "slack_chat_read", "params": {"channel_id": "C0123456789", "count": 50}}
```

`slack_chat_read` stores `{slack.messages}` (raw rows) and `{slack.text}`
(formatted lines) into run variables so a following `generate_text` node can
reason over the discussion. Channels must be listed in `read_channel_ids`
(the HITL channel is always readable) — fail-closed.

## Honest limitations

- **Verdicts need the configured HITL channel.** A click from any other
  channel is refused + audited; move the discussion, not the policy.
- **Incoming Webhook fallback is plain text only** — Slack incoming webhooks
  cannot render Block Kit buttons, so cards require the bot token. The
  fallback exists so `slack_send` works in minimal setups (notify-only).
- **Socket Mode needs `slack-sdk`.** One optional pure-Python package; the
  webhook mode has zero dependencies (stdlib only).
- **No thread replies / unfurling control in v1.** Cards post as standalone
  messages; `response_url`-based thread answers are on the roadmap.
- **Secrets never touch the journal.** The audit rows carry ids, actor
  (`tarelgo:slack:<user_id>`), channel and reasons — never tokens.

## License

MIT — see `LICENSE` in this folder.
