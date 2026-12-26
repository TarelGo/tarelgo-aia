# 📦 Spec: max-adapter (P1)

**Goal:** let AIKI agents send messages and request HITL approval in the MAX
messenger via the official Bot API (`platform-api2.max.ru`).

**Stack and dependencies:** Python, `httpx` + in-house pydantic models (MAX's
official SDKs are TS and Go only, hence our own thin client); incoming updates
arrive through the kernel's ingest door (`on_ingest`, Plugin API ≥1.4), with a
plugin background thread for long polling; a FastAPI router of our own is not
needed. Buttons and callback answers follow the `InlineKeyboardAttachment` /
`CallbackAnswer` schemas from dev.max.ru.

**Authorization:** `max_bot_token` (bot access_token, permanent) — kept only in
the secrets store; sent as the `Authorization: <token>` header (passing the
token in query params is no longer supported). Base domain is
`platform-api2.max.ru` (not `platform-api.max.ru`); add the Mintsifry
(Ministry of Digital Development) root certificate to the trusted store on the
server.

**Incoming events** (both modes, config `transport: webhook | long_polling`):

- **Webhook (production).** `POST /subscriptions` with body
  `{url, secret, update_types}`. The URL is public HTTPS:443 with a CA
  certificate, pointing at the kernel's ingest door:
  `https://<host>/ingest/max-adapter?key=...`. `secret` (5–256 chars,
  `A–Z a–z 0–9 -`) arrives with every update in the `X-Max-Bot-Api-Secret`
  header — compare constant-time, reject the delivery on mismatch (raise in
  `on_ingest`). Subscribe only to the needed types: `message_created`,
  `message_callback`, `bot_started`. MAX requirement: answer 200 within 30 s
  (the ingest door with its 15 s hook timeout fits); if no deliveries happened
  for 8 hours the subscription lapses, hence a background health-check
  (`GET /subscriptions`) and automatic re-subscription. One endpoint serves one
  bot; webhook and long polling must never be enabled at the same time.
- **Long polling (dev/fallback, no open ports).**
  `GET /updates?marker=&timeout=30&types=...` in a single background thread;
  the `marker` cursor is stored in the plugin kv, and after a restart it
  resumes from the last marker. Officially this mode is for development /
  testing only.

**Sending messages:**

- Text: `POST /messages?chat_id=…` (or `user_id=…` for direct dialogs), body:
  `text` ≤ 4000 chars, `format: html | markdown`, `notify`,
  `disable_link_preview`, `link` (reply/forward).
- Attachments (up to 12): `image / video / audio / file` via the two-step
  upload `POST /uploads?type=…` → URL → token in the message; files up to 4 GB;
  processing is asynchronous — catch `attachment.not.ready` and retry the send.
- Buttons: the `inline_keyboard` attachment; ≤ 30 rows, ≤ 7 buttons per row
  (rows with `link/open_app/request_*` — ≤ 3), button text 1–128 chars,
  `payload` ≤ 1024; for HITL — only `callback` buttons with intent color
  (positive/negative).
- Proactivity: a dialog is initiated by the user (`bot_started` /
  `message_created`); MAX has no 24-hour window or templates like WhatsApp —
  out-of-dialog notifications go to group chats/channels where the bot is an
  administrator. Do not collect the bot's chat list via `GET /chats` — the
  method was closed in June 2026; `chat_id` is fixed in the plugin config when
  the bot is connected.

**Handling responses:** the `message_callback` update carries
`callback {callback_id, payload}`; payload → verdict mapping into the kernel:
`approve` / `reject` / `custom:<id>`. Reply to the person who clicked with
`POST /answers` (`CallbackAnswer`): one call both shows a toast and updates
the card (status "accepted"). The verdict is attributed as
`by="max:<user_id>"`.

**HITL integration:** the kernel's `hitl.request` action forms the request,
the adapter polls `ctx.approvals_pending()` from a background thread, sends a
card with "Approve / Reject" buttons (+ custom buttons from the request) to
the config chat `hitl_chat_id`, waits for `message_callback`, resolves
`ctx.approval_resolve(id, approved, by="max:<user_id>")` and resumes the
Trail. Standalone approvals (`ctx.approval_request`) are announced in the same
channel.

**HITL flow diagram:**

```mermaid
sequenceDiagram
    autonumber
    participant Core as AIA Core (Trail)
    participant Plugin as max-adapter
    participant MAX as MAX Bot API
    participant Human as Supervisor (MAX)

    Core->>Core: wait_approval: trail paused, pending approval (TTL)
    Plugin->>Plugin: background poll of ctx.approvals_pending()
    Plugin->>MAX: POST /messages — card + Approve/Reject buttons
    MAX->>Human: message with buttons
    Human->>MAX: button press (payload: approve | reject | custom:42)
    MAX->>Plugin: message_callback update (webhook → on_ingest / long polling)
    Plugin->>MAX: POST /answers — toast + card status update
    Plugin->>Core: ctx.approval_resolve(id, approved, by="max:12345")
    Core->>Core: verdict applied, trail resumes (approved → THEN, reject → fallback)
    Note over Core,Human: silence until TTL expiry = REJECT (kernel nightly maintenance)
```

**Limits and security:**

- Rate: 30 req/s per bot, 2 messages/s per chat; on 429 — exponential backoff
  with jitter, respect `Retry-After` when present.
- Editing/deleting your own messages is possible only within 24 hours: update
  the status on the HITL card right after the click; delayed edits are
  impossible.
- Inbound is fail-closed: verify `X-Max-Bot-Api-Secret`, an `admin_user_ids`
  allowlist in config for the right to issue verdicts; raise the ingest door's
  daily cap `AIA_PLUGIN_INGESTS_PER_DAY` (default 500) to ≥ 5000 — every chat
  message consumes it.
- Secrets (`max_bot_token`, `max_webhook_secret`) — only in the secrets store,
  never in logs; audit — in security-audit.
- Observability: log `mid` (message_id), `callback_id`, `status`, `latency`,
  `error_code`; own events — `custom.max.*` via the event bus
  (Plugin API ≥2.0).

**Testing:** a bot is created on the dev.max.ru platform ("Chat bots" →
token) without verification — enough for tests in a direct dialog; for events
from group chats the bot must be an administrator. Test loop: long polling
without public HTTPS, then webhook via the ingest door. Publication and
production require a verified Russian legal entity / sole proprietor (up to
5 bots per organization; self-employed individuals and non-residents cannot
be verified); the token can be revoked for platform rule violations.

**Deliverables:** plugin.yaml, main.py (transport: webhook | long_polling +
sending + buttons), tests for `X-Max-Bot-Api-Secret`, callback → verdict
mapping, 429 backoff and `attachment.not.ready`, a Trail example `hitl.max`.

---

# 💎 Common to all three adapters

- Kernel contract: `message.send`, `hitl.request`, `chat.read` — adapters
  implement them, the kernel stays unchanged. Action node names in the tree
  use no dots: `max_send` / `max_hitl` / `max_chat_read` (the AIA validator
  allows only `[a-z][a-z0-9_]{1,39}`).
- `chat.read` for MAX is implemented natively via `GET /messages` (chat
  history with filters by `chat_id` and time) — a capability the WhatsApp and
  WeChat Bot APIs lack.
- Security: fail-closed, audit in security-audit, secrets — only in secrets.
- Observability: log `message_id`, `status`, `latency`, `error_code`.
- Queue: WhatsApp first (P0: faster to test, wider market), MAX second
  (P1: testing without verification, RU audience), WeChat third (verification
  is harder, covers Asia).
