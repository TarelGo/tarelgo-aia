# Forum Lead Harvesting

**Discourse latest topics -> NEURO qualification -> HITL verdict -> Telegram.**
Community leads without doom-scrolling the forum every evening: the pride reads, qualifies and proposes; you approve and answer.

## Install (one command)

```bash
python3 scripts/template-install.py forum-lead-harvesting \
    --url http://127.0.0.1:8000/<your-hidden-admin-path> \
    --passphrase '<panel-passphrase>'
```

## Setup (3 minutes)

1. Enable **discourse-bridge**, **text-guard**, **telegram-approval**, **notify-hub**. Paste the forum base URL + API key on the discourse-bridge page.
2. Bind the `Harvest forum leads` task in **Patrol** (e.g. daily 10:00, 1 run/day).
3. Every day: a lead list card on your phone (or "No leads today." — honest silence is an answer).
4. Optional: pair with **discourse-lead-tracker** — its `discourse_leads` action records NEW authors per topic into the leads journal (the CRM-side of the same pain).

## Files

| File | What it is |
|---|---|
| `template.yaml` | the panel-importable agent (`Lead Harvester`, breed NEURO) |
| `trail.json` | the bare tree |

## Honest notes

- The machine never ANSWERS the forum by itself. For a drafted reply use `discourse_search` -> `discourse_topic` (loads `{read_text}`) -> `generate_text` -> `wait_approval` -> `discourse_post_reply` (propose-mode) — the reply publishes only on your Approve, idempotent, with the pride conversation guard.
- Respects the forum: one read pass per day by default, no scraping loops.
