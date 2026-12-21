# telegram-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo Telegram Publisher** — content publishing into channels and
groups through the official Bot API: one formatted post, exactly once,
with the formatting the channel deserves. This is the CONTENT half of
Telegram in the Pride — ops alerts, retries and digests stay with the
bundled **notify-hub** (see `docs/SKILL_CONTRACTS.md`, `message.send`
vs `content.publish`).

| | |
|---|---|
| Actions | `tg_post` |
| Network | `api.telegram.org` by default; a self-hosted Bot API server **only** if its host is in `allowed_hosts` |
| Secrets | `bot_token` (Fernet-encrypted at rest, scrubbed from every error) |
| Config | `api_base`, `allowed_hosts`, `chat_id`, `parse_mode`, `disable_preview`, `silent` — every key carries a tooltip on the Plugins page |

## Setup

1. Create the bot with @BotFather, copy the token into the `bot_token`
   secret on the Plugins page.
2. Add the bot as an **administrator** to your channel (posting rights),
   or put the bot into the group and note the group id.
3. Fill `chat_id` in the config: `@mychannel` for public channels,
   `-100...` for groups/supergroups.
4. Rescan → Enable. The whole setup lives on one Plugins-page card.

## Tree node

```json
{"act": "tg_post",
 "params": {"chat_id": "@mychannel",
            "title": "Weekly digest",
            "text": "{text}\n\nFull post: {utm.link}",
            "parse_mode": "HTML", "silent": false}}
```

`{text}` is replaced by the run's draft (`llm_output`) — put
`generate_text` and `utm_build` before the publish node. Returns
`posted to Telegram (message_id N)`.

## Tips

- **Draft-first:** insert `{"act": "wait_approval", "params": {"prompt":
  "Publish to the channel?", "via": "telegram"}}` right before `tg_post`
  — the run pauses, the verdict arrives from the phone, silence rejects.
- `disable_preview` defaults to true: a cleaner feed, no preview cards
  under every link. Set it per post when the card is what you want.
- `parse_mode` `HTML` is the recommended default — MarkdownV2 requires
  strict entity escaping and fails whole messages on a single stray `_`.
- The publisher refuses posts over 4000 chars (Telegram's own limit is
  4096): long digests belong on the forum/blog, with the link here.
- Self-hosted Bot API server? Put its host into `allowed_hosts` and set
  `api_base` — until then only the official host is callable, by design.
