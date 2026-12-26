# chat-connect — Microsoft Teams + Gmail behind one bridge

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). The
messenger + mail providers from the integrations shortlist behind one
uniform bridge.

Slack is intentionally NOT here: the pack's **`slack-adapter`** owns the
Slack transport and posting (kernel contract `message.send` /
`hitl.request` / `chat.read`, Block Kit HITL cards). This plugin covers
the providers slack-adapter does not.

## Providers

| Provider | Auth | Secret (Plugins page) | Fixed API host |
|---|---|---|---|
| Microsoft Teams | Graph token with `ChannelMessage.Send` | `microsoft_token` = plain token | `graph.microsoft.com` |
| Gmail | OAuth token with `gmail.send` | `google_token_gmail` = plain token | `gmail.googleapis.com` |

## Actions

| Action | Params | What it does |
|---|---|---|
| `chat_providers` | — | catalog + secret formats |
| `chat_test` | `provider` | cheap authenticated ping (sends NOTHING) |
| `chat_post_message` | `provider`=teams, `team_id` + `channel_id`, `text` | one message to a Teams channel; message id → `vars["chat"]["message_ref"]` |
| `chat_send_mail` | `to`, `subject`, `text`, `from_?`, `cc?` | plain-text email via Gmail; `message_id` → `vars["chat"]["message_id"]` |

Structured answer of every call: `vars["chat"]` =
`{provider, what, ok, status, json, text}`.

Config key: `default_from` (label-only From header for Gmail; the API
still sends AS the token's account).

## Security posture

- https only, fixed vendor hosts, no redirects followed, 25 s timeout;
- secrets only into the Authorization header — never in details, logs or
  events;
- message/mail bodies capped at 40 000 chars, subject at 500; Graph ids
  are allowlist-validated (no CR/LF, no traversal); every recipient is a
  validated email; the Gmail envelope is RFC-compliant MIME built by the
  stdlib `email` package;
- refusals (unknown provider, missing secret, malformed id/email,
  oversized text) emit `custom.chat.refused`.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `graph.microsoft.com`, `gmail.googleapis.com` | the two vendor hosts |
| `secrets` | `microsoft_token`, `google_token_gmail` | credentials per provider |
| `fs` | false | no local files |
| `approvals` / `tasks` / `pride` / `ingest` | false | outbound bridge only |

## Example

```json
{"act": "chat_post_message",
 "params": {"provider": "teams", "team_id": "…", "channel_id": "…",
            "text": "Run {run_id} finished: {text}"}}
```

```json
{"act": "chat_send_mail",
 "params": {"to": "ops@example.com", "subject": "Nightly report",
            "text": "{llm_output}"}}
```

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/chat-connect/tests -q
```

## Notes

- The Gmail token is separate (`google_token_gmail`) from the
  calendar/drive tokens of the sibling plugins — paste the same Google
  token in each plugin when the scopes overlap.
- Tokens expire: keep `oauth-token-manager` fresh on the client side and
  paste a new access token here when the 401s start.
- Teams posting targets a channel (`teams/{team}/channels/{channel}/
  messages`); chat-level DMs go through `/me/chats/{id}/messages` via
  the generic Graph surface when needed.
