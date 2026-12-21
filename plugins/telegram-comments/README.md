# telegram-comments (social.comment → `tg_comment`)

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Replies in a channel's **linked discussion group** through the Bot API
(`sendMessage` with `reply_to_message_id`). This is the CONTENT-traffic
sister of `telegram-publisher` — ops alerts stay with notify-hub.

How Telegram comments actually work: every channel can have a linked
discussion group; the channel post is auto-forwarded there, and its
comments are replies to that forward. To reply, the tree needs the
**message id inside the discussion group** — it is the tail of every
comment link (`/t/<group>/<id>`), or arrives from a monitor step that
reads the group.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | — (fixed host `api.telegram.org`; self-hosted Bot API only via `allowed_hosts`) | prompt-injected trees cannot aim the adapter elsewhere |
| `secrets` | `bot_token` | the same bot the publisher uses; Fernet-encrypted at rest |
| `fs` | no | nothing to store |
| `approvals` / `ingest` / `tasks` / `pride` | no | nothing to pause, receive or submit |

## Setup

1. The bot must be a member of the discussion group (and the channel).
2. Grab the group's numeric id: forward any group message to
   @userinfobot-style helpers, or read it from an update. Groups are
   **negative** (`-100…`).
3. Fill `discussion_chat_id` on the Plugins page. Trees can still
   override per call with `chat_id` — the default exists so a tree
   cannot be nudged into commenting somewhere new.

## Action `tg_comment`

| Param | Required | Meaning |
|---|---|---|
| `target_id` | yes | numeric message id **in the discussion group** to reply to |
| `text` | yes | the reply; `{text}` is replaced by the run's draft |
| `chat_id` | no | override the discussion group for this call |
| `parse_mode` / `disable_preview` / `silent` | no | per-call overrides of the plugin config |

Caps: 4000 chars. Returns the new `message_id`.

> **Tip:** a deleted target FAILS the action — the plugin deliberately
> does not set `allow_sending_without_reply`, so a stale tree cannot
> silently post top-level messages into the group.

## Tree recipe

```json
{"act": "tg_comment", "params": {"target_id": "{comment_id}", "text": "{text}"}}
```

## Honest refusals

- `message to reply not found` / `message thread not found` — the target
  is gone or the chat id is wrong (the platform's own description
  surfaces, scrubbed);
- `bot was blocked` / `need admin rights` — the bot lacks membership or
  posting rights in the discussion group.
