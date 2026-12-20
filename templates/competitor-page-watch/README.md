# Competitor Page Watch («Дозор»)

**Page changed -> NEURO explains what changed and why it matters -> ONE message in Telegram.**
The most understandable pain in the pack: "I don't see what my competitor is doing". Setup once — every change surfaces in minutes, not weeks.

## Install (one command)

```bash
python3 scripts/template-install.py competitor-page-watch \
    --url http://127.0.0.1:8000/<your-hidden-admin-path> \
    --passphrase '<panel-passphrase>'
```

## Setup (2 minutes)

1. Enable **page-watch**, **text-guard**, **notify-hub** on the Plugins page.
2. Put your Telegram channel into notify-hub's `channels_json` (see its README).
3. On the **page-watch** page add the competitor pages you watch (interval in minutes) and point each page's **trigger task** at the imported task `Explain the change`. page-watch injects `{page_url}` / `{page_text}` / `{page_hash}` into it.
4. The first check records a baseline (no alert). Every real change -> one digest message.

## Files

| File | What it is |
|---|---|
| `template.yaml` | the panel-importable agent (`Competitor Watch`, breed AIKI) |
| `trail.json` | the bare tree (paste as the page-watch trigger task) |

## Honest notes

- Works on **static pages and RSS**; for JS-heavy sites use `web-eye` (`we_open` + `we_extract`), not page-watch. Captchas and login walls are out of scope — say so to stakeholders.
- The NEURO call goes through the OR-chain; with `LOCAL_LLM_BASE_URL` set (Ollama) the whole watch runs fully offline.
- `notify_send` is fire-and-forget observation — no human verdict needed to LOOK. Add a `wait_approval` before any ACTION against a competitor.
