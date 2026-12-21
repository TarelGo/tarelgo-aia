# discord-approval (free plugin, Plugin API >= 1.1)

**Version:** 1.1.2 · **License:** MIT · **Author:** TarelGo

Brings the AIA approval queue (`wait_approval`) to a Discord channel and
lets you resolve it from anywhere. Ships with the `discord_send` tree
action.



- Transport: **plain REST polling** — one `GET /channels/{id}/messages`
  call every 10 s with an `after` cursor. No Gateway websocket, no
  interactions webhook, nothing to expose on your VPS.
- Security: token in the Fernet-encrypted secret namespace, sent only in
  the `Authorization` header (never in URLs); only the configured
  `channel_id` is served; only `allowed_users` can approve/reject; a
command from a non-allowlisted user is refused AND recorded in the
security-audit journal (`custom.discord.refused`, v1.3.1-security1); normal
  chatter is ignored — the bot reacts only to `!aia ...` commands; every
  verdict is attributed `discord:<user_id>` in the journal.
- Load: ~1 request per 10 s while idle — negligible for 1–2 runs/day.

## Setup

1. [Discord Developer Portal](https://discord.com/developers/applications)
   → New Application → **Bot** → copy the token.
2. On the Bot page enable **Message Content Intent** (privileged toggle,
   instant for servers under 100). Without it the bot sees empty messages.
3. **OAuth2 → URL Generator**: scope `bot`; permissions
   `View Channels`, `Read Message History`, `Send Messages`; open the
   generated URL and invite the bot to your server.
4. In Discord: Settings → Advanced → **Developer Mode** ON → right-click
   the target channel → **Copy Channel ID**.
5. AIA admin panel → **Settings → Plugins** → enable `discord-approval`;
   paste the token into the `bot_token` secret; paste the channel id into
   the `channel_id` config → **Save config**.
6. The bot posts a one-line "connected" notice (proof the send path works).
7. Type `!aia status` in the channel — the bot refuses and shows your user
   id; put it into `allowed_users` (comma-separated for several admins)
   → **Save config**. `!aia status` now works.

## Commands (allowed users only)

| Command | Effect |
|---|---|
| `!aia status` | list pending approvals with ids and expiry |
| `!aia approve 12` | approve approval #12, the run resumes |
| `!aia reject 12` | reject approval #12, fallback branches execute |
| `!aia help` | command reference |

Approving runs in the background: the resumed tree may take up to a minute
(LLM calls) — you get an acknowledgement immediately and the outcome as a
second message.

## Tree action

```json
{"act": "discord_send", "params": {"message": "Report ready: {text}"}}
```

`{text}` is replaced by the run's `generate_text` output, like kernel
publish actions.

## Notes

- If both telegram-approval and discord-approval are enabled, both announce
  the same pending approvals — mirror by design, silence never approves.
- Unanswered approvals still expire as REJECT per the kernel TTL — the
  channel is a convenience, not a dependency.
- REST polling intentionally skips the Gateway: a websocket connection
  would cost RAM and reconnect logic for zero benefit at this scale.
