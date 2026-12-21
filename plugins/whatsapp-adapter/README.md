# whatsapp-adapter — WhatsApp Cloud API transport for TarelGo AIA

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Free community plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
Thin kernel, thick plugins: this adapter implements the kernel transport
contract without touching the kernel.

| Contract | Action node | What it does |
| --- | --- | --- |
| `message.send` | `wa_send` | text / image / document / video / audio / sticker / buttons / list / template |
| `hitl.request` | `wa_hitl` | creates a standalone kernel approval and announces it with Approve/Reject buttons |
| `chat.read` | `wa_chat_read` | returns cached inbound traffic (Cloud API has **no** history endpoint) |

Run-pausing HITL works out of the box: trees using the kernel's `wait_approval`
with `via="whatsapp"` are announced automatically and resolved from WhatsApp.
Verdicts land in the journal as `tarelgo:whatsapp:<wa_id>`; silence before the
TTL is a REJECT (kernel fail-safe).

## Permissions

| Permission | Value | Why |
| --- | --- | --- |
| network | `graph.facebook.com` | Cloud API sends (ctx.http, host-allowlisted) |
| secrets | `waba_access_token` | permanent system-user token |
| secrets | `waba_app_secret` | X-Hub-Signature-256 verification (optional but recommended) |
| secrets | `waba_verify_token` | token the bridge echoes during Meta GET verification |
| fs | true | audit JSONL + inbound cache under `data/plugins/whatsapp-adapter/` |
| approvals | true | `approvals_pending()` polling + `approval_resolve()` |
| ingest | true | receives Meta webhook deliveries on `/ingest/whatsapp-adapter` |

## Setup

1. Copy the folder into `AIA_PLUGINS_DIR` (default `plugins/`), press **Rescan**, then **Enable**.
2. Set the secrets on the Plugins page: `waba_access_token` (permanent token from
   Meta Business Manager > System Users), `waba_app_secret`, `waba_verify_token`
   (any random string — the bridge will echo-verify against it).
3. Set the config: `waba_number_id` (sender phone id), `waba_api_version`
   (default `v21.0`), `waba_hitl_chat_id` (who receives HITL cards),
   `waba_admin_ids` (who may verdict — **empty allowlist refuses everyone**).
4. Start the bridge sidecar (Meta must GET-verify the callback URL by echoing
   `hub.challenge`, which the kernel ingest door cannot answer):

   ```bash
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_VERIFY_TOKEN=<same as waba_verify_token> \
   TARELGO_BRIDGE_INGEST_URL=https://<your-aia-host>/ingest/whatsapp-adapter?key=<key> \
     python main.py serve --host 127.0.0.1 --port 8077
   ```

5. In the Meta App dashboard set the callback URL to
   `https://<bridge-host>/webhook/whatsapp` and subscribe to the `messages` field.
   The bridge forwards every POST to the kernel ingest door; the plugin verifies
   `X-Hub-Signature-256` and resolves verdicts.

## Limits enforced by the adapter

- text body <= 4096 chars, buttons <= 3 (title <= 20, id <= 256),
- lists <= 10 sections and <= 10 rows total, list button title <= 20,
- HTTP 429/5xx -> exponential backoff ladder (1s, 2s, 4s, 8s); Meta's
  `Retry-After` header is not exposed by `ctx.http`, the ladder replaces it,
- templates are mandatory for proactive messages outside the 24h window —
  send them via `wa_send` with `template: {name, language, components}`.

## Security

- fail-closed: bad signature -> delivery rejected (500, Meta retries);
- verdicts only from `waba_admin_ids`; everything else is audited and refused;
- secrets only in the kernel secrets store, never in logs;
- every send/verdict/webhook lands in `data/plugins/whatsapp-adapter/audit.jsonl`
  (`message_id`, `status`, `latency_ms`, `error_code`) and in the
  `custom.tarelgo.whatsapp.*` event bus namespace (AIA v0.6.0+).

## Testing

```bash
python -m pytest tests/ -q
```

Tests run fully offline against a fake kernel context (signature checks,
button/list builders, verdict mapping, 429 backoff).

## Quick start

1. Copy the folder into `plugins/`, **Rescan** → **Enable**.
2. Secrets: `waba_access_token`, `waba_app_secret`, `waba_verify_token`.
3. Config: `waba_number_id`, `waba_hitl_chat_id`, `waba_admin_ids`.
4. Start the bridge: `python main.py serve` (env `TARELGO_BRIDGE_VERIFY_TOKEN`,
   `TARELGO_BRIDGE_INGEST_URL` — the full ingest URL from the Plugins page).
5. In the Meta App set the callback `https://<host>/webhook/whatsapp`, subscribe to `messages`.
6. In Trails: `{"act": "wait_approval", "params": {"prompt": "...", "via": "whatsapp"}}` —
   the card arrives in WhatsApp, a button verdict brings the Trail back to life.
