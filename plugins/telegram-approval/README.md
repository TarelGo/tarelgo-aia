# telegram-approval (free plugin, Plugin API >= 1.1)

Brings the AIA approval queue (`wait_approval`) to a Telegram chat and lets
you resolve it from your phone. Ships with the `telegram_send` tree action.

- Transport: **long polling** — the plugin calls `api.telegram.org` and
  holds the connection for ~15 s per cycle. No webhook, no public endpoint,
  nothing to expose on your VPS.
- Security: token in the Fernet-encrypted secret namespace; only the
  configured `chat_id` is served; only `allowed_users` can approve/reject;
  every verdict is attributed `telegram:<user_id>` in the journal; the bot
  token is scrubbed from all error text.
- Load: ~1 request per 15 s while idle, a handful of calls per approval —
  negligible for 1–2 runs/day.

## Setup

1. Create a bot with [@BotFather](https://t.me/BotFather) → `/newbot`,
   copy the token.
2. AIA admin panel → **Settings → Plugins** → enable `telegram-approval`.
3. Secrets block: paste the token into `bot_token` → **Save bot_token**.
4. Send any message to your bot in Telegram (private chat is easiest).
   The bot replies with the exact values to configure:
   - `chat_id` — the chat the bot serves (numbers starting with `-` are
     group chats);
   - `allowed_users` — your Telegram user id (comma-separated to allow
     several admins).
5. Paste both into the plugin **config** form → **Save config**.
6. Send `status` to the bot. Done.

> Group chats: by default Telegram bots in groups only see commands
> (`/status` works, plain `status` may not). Either run the bot in a
> private chat or disable *Group Privacy* via BotFather
> (`/setprivacy` → Disable).

## Commands (allowed users only)

| Command | Effect |
|---|---|
| `status` | list pending approvals with ids and expiry |
| `approve 12` | approve approval #12, the run resumes |
| `reject 12` | reject approval #12, fallback branches execute |
| `help` | command reference |

Approving runs in the background: the resumed tree may take up to a minute
(LLM calls) — you get an acknowledgement immediately and the outcome as a
second message.

## Tree action

```json
{"act": "telegram_send", "params": {"message": "Report ready: {text}"}}
```

Optional `params.chat_id` override for a second chat. `{text}` is replaced
by the run's `generate_text` output, like kernel publish actions.

## Notes

- If both telegram-approval and discord-approval are enabled, both announce
  the same pending approvals — mirror by design, silence never approves.
- Unanswered approvals still expire as REJECT per the kernel TTL — the chat
  is a convenience, not a dependency.
- The plugin never marks itself degraded while idle without a token; it
  waits for the setup to complete.
