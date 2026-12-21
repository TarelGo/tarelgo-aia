# max-adapter — MAX messenger Bot API transport for TarelGo AIA

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Free community plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
Thin kernel, thick plugins: this adapter implements the kernel transport
contract without touching the kernel.

| Contract | Action node | What it does |
| --- | --- | --- |
| `message.send` | `max_send` | text (<= 4000) + inline keyboard, html/markdown, reply |
| `hitl.request` | `max_hitl` | creates a standalone kernel approval and announces it with buttons |
| `chat.read` | `max_chat_read` | **native** chat history via `GET /messages?chat_id=...` — impossible in WhatsApp/WeChat |

Run-pausing HITL works out of the box: trees using the kernel's `wait_approval`
with `via="max"` are announced automatically and resolved from MAX.
Verdicts land in the journal as `tarelgo:max:<user_id>`; silence before the
TTL is a REJECT (kernel fail-safe).

## Permissions

| Permission | Value | Why |
| --- | --- | --- |
| network | `platform-api2.max.ru` | Bot API sends/subscriptions/updates (ctx.http, host-allowlisted) |
| secrets | `max_bot_token` | bot access_token (header `Authorization`, query params are dead) |
| secrets | `max_webhook_secret` | 5–256 chars, checked against `X-Max-Bot-Api-Secret` (fail-closed) |
| fs | true | audit JSONL + inbound cache + long-polling `marker` |
| approvals | true | `approvals_pending()` polling + `approval_resolve()` |
| ingest | true | receives MAX webhook deliveries on `/ingest/max-adapter` |

## Setup (webhook — production)

1. Copy the folder into `AIA_PLUGINS_DIR`, press **Rescan**, then **Enable**.
2. Set the secrets: `max_bot_token` (platform > Chatbots → token),
   `max_webhook_secret` (invent 5–256 chars `A-Z a-z 0-9 -`).
3. Config: `transport=webhook` (default), `max_hitl_chat_id`,
   `max_admin_user_ids` (empty = nobody verdicts), `ingest_url` = the full
   kernel ingest URL with the key (`https://<host>/ingest/max-adapter?key=...`).
4. The plugin subscribes itself (`POST /subscriptions` with `secret` and
   `update_types: [message_created, message_callback, bot_started]`) and a
   health loop re-subscribes whenever MAX drops it (MAX auto-unsubscribes
   after 8 h without successful deliveries).
   **No bridge needed** — MAX only requires HTTP 200 within 30 s, which the
   ingest door satisfies. Requirements: public HTTPS on port **443** with a
   CA certificate (self-signed is rejected by MAX).

## Setup (long polling — dev/fallback, no open ports)

Set `transport=long_polling`. One background thread runs
`GET /updates?marker=...&timeout=20&types=...` with a persisted `marker`
cursor. Officially a dev-only mode in MAX; do not run webhook and polling
together (the API forbids it).

## Limits enforced by the adapter

- text <= 4000 chars (not 4096 — that's Telegram), button text 1..128,
  callback payload <= 1024, url <= 2048, <= 30 rows, <= 7 buttons per row
  (rows with `link`/`open_app`/`request_*` — <= 3);
- rate limits: 30 req/s per bot, 2 msg/s per chat; HTTP 429/5xx -> exponential
  backoff ladder (1s, 2s, 4s, 8s);
- `attachment.not.ready` (async upload pipeline) -> one automatic retry;
- edit/delete of own messages works only within 24 h — the adapter never
  edits HITL cards, it sends the outcome as a fresh message;
- `GET /chats` is gone (removed June 2026) — pin the chat id in config after
  the bot's first `message_created` update;
- media uploads (two-step `POST /uploads` -> token, up to 4 GB) need a binary
  transport and are on the roadmap: v1 covers text + keyboards, which is
  everything HITL needs.

## Security

- fail-closed: missing/mismatched `X-Max-Bot-Api-Secret` -> delivery rejected;
- verdicts only from `max_admin_user_ids`;
- secrets only in the kernel secrets store, never in logs;
- audit lines in `data/plugins/max-adapter/audit.jsonl`
  (`message_id`/`mid`, `status`, `latency_ms`, `error_code`) and events in
  `custom.tarelgo.max.*` (AIA v0.6.0+);
- token can be revoked by MAX for platform-rules violations — the adapter
  surfaces 401 loudly in the event bell.

## Testing

```bash
python -m pytest tests/ -q
```

Offline against a fake kernel context: secret check, callback payload mapping,
allowlist, 429 backoff, `attachment.not.ready` retry, keyboard limits, marker
persistence, subscription self-heal, native chat.read formatting.

## Quick start

1. Copy the folder into `plugins/`, **Rescan** → **Enable**.
2. Secrets: `max_bot_token`, `max_webhook_secret`.
3. Config: `max_hitl_chat_id`, `max_admin_user_ids`, `ingest_url`.
4. For dev without public HTTPS: `transport=long_polling`.
5. In Trails: `{"act": "wait_approval", "params": {"prompt": "...", "via": "max"}}` —
   the card with buttons arrives in MAX, the `tarelgo:approve:<id>` payload returns
   the verdict and the Trail resumes.

## Verification

A bot is created on the dev.max.ru platform without verification (token right
away, test in a personal dialog; a bot in groups must be an administrator).
Publishing and production require a verified Russian legal entity / sole
proprietor (up to 5 bots per organization; self-employed individuals and
non-residents cannot be verified).
