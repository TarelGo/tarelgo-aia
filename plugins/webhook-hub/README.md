# webhook-hub — universal inbound webhooks

**Version:** 1.1.1 · **License:** MIT · **Author:** TarelGo

ANY service that can POST JSON — GitHub, Grafana, uptime robots, home
automation, your own scripts — gets a token-gated door into the pride.
The kernel door (`/ingest/webhook-hub?key=...`, shown on the Plugins
page) already did the bearer auth, the 64 KB body cap and the daily cap;
this plugin adds the integration logic in one admin-edited secret.

> **v1.1 — fail-closed HMAC.** Every hook verifies an HMAC-SHA256
> signature **by default**. A hook without a secret is refused (mode
> `log` and mode `task` alike) and the attempt is recorded in the
> security-audit journal. Running without HMAC is an explicit per-hook
> decision (`verify_hmac: optional`) that is loudly re-reported at every
> plugin startup.

## The hook definition (`hooks_json` secret)

```json
{
  "ci":     {"mode": "log", "secret": "whsec-123",
             "sig_header": "x-hub-signature-256", "max_per_hour": 60},
  "deploy": {"mode": "task", "agent_id": 3, "task_name": "Webhook deploy",
             "tree": {"act": "notify_admin",
                      "params": {"message": "payload {{hook_json}}"}},
             "allow_ips": "10.0.0.0/8,203.0.113.7"}
}
```

Per hook:

| Field | Meaning |
|---|---|
| `mode` | `log` — journal + event bell; `task` — submit a REAL kernel task via `ctx.tasks_submit` (tree validator, active agent, per-plugin daily cap all apply) |
| `secret` | HMAC-SHA256 secret. **Required while `verify_hmac` is `required`** (the default). With `verify_hmac: optional` the hook may run without one — but if a secret IS set, the signature is enforced anyway |
| `verify_hmac` | `required` (default) / `optional` — per-hook override of the plugin-wide setting. `optional` means an unsigned delivery is accepted and the fact is loudly recorded |
| `sig_header` | signature header (default `x-hub-signature-256`); value may be `sha256=<hex>` or a bare hex digest |
| `allow_ips` | optional comma list of IPs / CIDR networks allowed to call the hook |
| `max_per_hour` | per-hook hourly cap (default 60) |
| `dedupe` | default on: an identical body within 1 h is skipped (GitHub retries deliveries) |
| `tree`, `agent_id`, `task_name` | task mode: the Action Tree template, the target agent, the task name |

**Placeholders** (replaced in string values before submission):
`{{hook_json}}` (compact JSON of the payload), `{{hook_raw}}` (raw body),
`{{hook_ip}}`, `{{hook_id}}`.

**Hook selection**: append `?hook=<id>` to the URL (or send `X-Hub-Id`).
With exactly one hook defined the id can be omitted.

## The HMAC gate, precisely

| Situation | Result |
|---|---|
| `verify_hmac: required` (default), hook has **no secret** | **refused** — no journal write, no task; audit event `custom.webhook.rejected_no_secret` |
| secret set, **signature missing or wrong** | **refused**; audit event `custom.webhook.rejected_bad_hmac` |
| secret set, signature valid | accepted (`200` at the kernel door) |
| `verify_hmac: optional`, no secret | accepted, journal row marked `[unsigned, verify_hmac=optional]`; audit event `custom.webhook.hmac_optional` at **every startup** |
| `verify_hmac: optional`, secret set | signature enforced as usual (optional never means "ignore the secret") |

Two independent settings choose the default policy:

- the `verify_hmac` config key on the Plugins page (default `required`);
- the `TARELGO_WEBHOOK_HMAC_REQUIRED` env var (`true` by default, see
  `.env.example`) — followed only while the config key is left empty.

A per-hook `verify_hmac` field in `hooks_json` overrides both. There are
no other ways to disable verification — the fail-closed default is baked
into the manifest.

**About HTTP status codes**: the plugin refuses at the auth layer; the
kernel door (untouched by this plugin) answers its standard non-2xx with
an opaque `plugin hook failed (ref ...)` for ANY hook refusal — the
precise reason (`rejected_no_secret` / `rejected_bad_hmac`) lives in the
security-audit journal and the server-side event log, never in the HTTP
body. Callers that retry on non-2xx (Discourse-style) keep retrying
harmlessly; the refusal never executes anything.

**Migrating from v1.0** (breaking change): hooks that worked without a
secret now need one. Generate a secret, compute the signature over the
raw body and send it in the signature header:

```bash
SECRET=$(openssl rand -hex 32)
BODY='{"alert":"ci-failed"}'
SIG=$(printf '%s' "$BODY" | openssl dgst -sha256 -hmac "$SECRET" -hex | awk '{print $2}')
curl -X POST "https://your-aia/ingest/webhook-hub?hook=ci" \
     -H "Authorization: Bearer <ingest key>" \
     -H "X-Hub-Signature-256: sha256=$SIG" \
     -d "$BODY"
```

If you really must accept unsigned deliveries for one hook, set
`"verify_hmac": "optional"` on THAT hook — the security audit will
remind you about it at every startup, forever.

## Action

| Action | Params | Result |
|---|---|---|
| `hub_tail` | `hook_id?`, `n?` (≤100) | `{hub.events}` — the recent ingest journal (meta + payload excerpt), `{hub.text}` |

The journal lives in the fs jail: `data/plugins/webhook-hub/ingested.jsonl`
— greppable on the VPS with plain jq.

## Permissions

| Permission | Why |
|---|---|
| `ingest: true` | receives webhooks through the kernel door (API 1.4) |
| `tasks: true` | mode `task` submits real kernel tasks |
| `fs: true` | journal + dedupe ledger + hourly-cap state in the data dir |
| `secrets: [hooks_json]` | hook definitions incl. HMAC secrets, Fernet at rest |
| events: `custom.webhook.*` | HMAC refusals and the optional-mode warnings for the security-audit journal |

## Pair it with the Notify Hub

A `task` tree can end in `notify_send` — the webhook event lands in your
Telegram/Discourse/email. Composition happens in trees, never in
plugin-to-plugin calls:

```json
{"op": "THEN", "items": [
  {"act": "notify_admin", "params": {"message": "CI: {{hook_json}}"}},
  {"act": "notify_send", "params": {"channel": "main",
          "title": "CI event", "text": "{{hook_json}}"}}
]}
```
