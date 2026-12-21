# discord-publisher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**TarelGo Discord Publisher** — content publishing into server channels
through the channel's own incoming webhook: the most restricted Discord
publishing credential (it can only post into the one channel it belongs
to, so a leaked webhook costs one channel, not one server). Ops alerts
and retries stay with the bundled **notify-hub**
(`docs/SKILL_CONTRACTS.md`).

| | |
|---|---|
| Actions | `discord_post` |
| Network | the webhook's host, checked against `allowed_hosts` (default: official `discord.com` + legacy `discordapp.com`) |
| Secrets | `webhook_url` (Fernet-encrypted at rest, scrubbed from every error) |
| Config | `allowed_hosts`, `default_thread_id` — both with tooltips on the Plugins page |

## Setup

1. In Discord: channel settings → Integrations → Webhooks → New Webhook
   → Copy URL.
2. Paste it into the `webhook_url` secret on the Plugins page.
3. Rescan → Enable.

## Tree node

```json
{"act": "discord_post",
 "params": {"title": "Release notes",
            "content": "{text}\n\nFull changelog: {utm.link}",
            "thread_id": "123456789"}}
```

`{text}` is replaced by the run's draft (`llm_output`). Every call uses
`?wait=true`, so the result names the real `message_id` — the journal
shows what landed.

## Tips

- **Draft-first:** a `wait_approval` node before `discord_post` makes
  the tree human-in-the-loop; silence rejects.
- `username`/`avatar_url` override the webhook's own name and avatar
  per post — handy when one webhook serves several personas.
- `thread_id` targets a thread instead of the channel root; set a
  default in the config so every scheduled post lands in the same
  thread.
- Messages are capped at 1900 chars (Discord's limit is 2000): long
  content belongs on the blog/forum, with the link here.
