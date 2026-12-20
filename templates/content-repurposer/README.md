# Content Repurposer — the pet Trail

**RSS item -> NEURO retelling -> guarded draft -> HITL in Telegram -> publish.**
One verdict, one post. Nothing reaches the channel without a human "Approve" — silence never approves, an expired card resolves as REJECTED.

This is the scenario the pack shows first: it is the fastest way to see the whole machine working — sources, NEURO, the security guard, HITL and a publisher — in one chain.

## Install (one command)

```bash
python3 scripts/template-install.py content-repurposer \
    --url http://127.0.0.1:8000/<your-hidden-admin-path> \
    --passphrase '<panel-passphrase>'
```

The script logs into the panel with your passphrase and imports the agent (`Content Repurposer`, breed AIKI) with the task below. No extra dependencies (stdlib only).

## Files

| File | What it is |
|---|---|
| `template.yaml` | the panel-importable agent (name, persona, the task tree) |
| `trail.json` | the bare tree, for the rss-reader feed trigger or manual paste |

## Setup (2 minutes)

1. Enable **rss-reader**, **text-guard**, **telegram-approval**, **telegram-publisher** on the Plugins page (the install script prints the exact list if something is off).
2. Paste the BotFather token into **telegram-publisher** (and telegram-approval's setup wizard) and set your channel, e.g. `@yourchannel` (edit the `tg_post` params in the task if your channel differs).
3. On the **rss-reader** page add your feed and set its **trigger**: agent = `Content Repurposer`, task name = `Repurpose one item`, tree = paste `trail.json`. The `{{item_title}}` / `{{item_link}}` / `{{item_summary}}` placeholders are filled per item by the poller.
4. That's it. Every fresh item becomes a pending approval card on your phone. **Approve** -> it posts. **Reject or silence** -> it dies with the trail, audited.

## Swap the last mile

The pipeline stays the same end to end; change only the final action:

- `wordpress_post` / `ghost_post` / `devto_post` / `mastodon_post` — blog and social publishers;
- `discourse_post_topic` — your own forum;
- drop `wait_approval` for auto-publish — not recommended: the HITL pause is the pack's promise ("the pride drafts, you decide").

## Honest notes

- Works on static RSS feeds; JS-only sites belong to `web-eye`, not to RSS.
- `text_guard` in `block` mode fails the run loudly on a dirty draft — a blocked draft never reaches your phone half-cleaned.
- The LLM call goes through the OR-chain; with `LOCAL_LLM_BASE_URL` set (Ollama) this whole scenario runs fully offline.
