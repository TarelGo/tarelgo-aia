# discord-comments (social.comment → `discord_comment`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Replies to Discord messages through the **Bot API** (`POST
https://discord.com/api/v10/channels/{id}/messages` with a
`message_reference`). The API host is fixed to `discord.com`.

Why a bot token when `discord-publisher` rides a webhook? A webhook is
an anonymous megaphone into ONE channel; a reply carries an **identity**
(the bot shows up as a member, threading and reactions work, moderators
can see exactly who wrote what). The bigger credential gets the bigger
care: Fernet at rest, scrubbed from every error, one-click revocation in
the developer portal.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (fixed host `discord.com`, hard-coded) | no admin-configured targets |
| `secrets` | `bot_token` | the bot's token from the developer portal |
| `fs` | no | nothing to store |
| `approvals` / `ingest` / `tasks` / `pride` | no | nothing to pause, receive or submit |

## Setup

1. Developer portal → your bot application → **Bot** → reset and copy
   the token into the `bot_token` secret.
2. Invite the bot to your server with the scopes `bot` +
   `applications.commands` and the permissions it actually needs:
   **View Channels, Send Messages, Read Message History**. Nothing else
   — no Administrator.
3. Developer mode ON in Discord: right-click a channel → *Copy Channel
   ID*; right-click a message → *Copy Message ID*.
4. Fill `default_channel_id` (the channel whose comments the pride
   serves). Trees override per call with `channel_id`.

## Action `discord_comment`

| Param | Required | Meaning |
|---|---|---|
| `target_id` | yes | numeric message id to reply to |
| `text` | yes | the reply; `{text}` is replaced by the run's draft |
| `channel_id` | no | override the default channel for this call |

Caps: 2000 chars. Returns the `discord.com/channels/…` message URL.

> **Tip:** a deleted target FAILS the action — the plugin never fakes a
> top-level post, so a stale comment tree fails in the open instead of
> polluting the channel.

## Tree recipe

```json
{"act": "discord_comment", "params": {"target_id": "{msg_id}", "text": "{text}"}}
```

## Honest refusals

- `403` — the bot lacks View/Send/Read-History in the channel;
- `404` — unknown channel or deleted target message;
- `401` — the token was reset or revoked — re-paste it.
