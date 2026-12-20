# Template Library

Six ready Trails. Each is a folder: `template.yaml` (panel-importable agent), `trail.json` (the bare tree) and a `README.md` (setup + honest notes). One command each, zero code:

```bash
python3 scripts/template-install.py <name> \
    --url http://127.0.0.1:8000/<your-hidden-admin-path> \
    --passphrase '<panel-passphrase>'
```

The script logs into your panel with the passphrase (stdlib only, no extra dependencies) and imports the agent + its task. It prints the plugins to enable and the exact next step.

> Platform APIs evolve — check the Access column in [PLUGINS.md](../PLUGINS.md) before planning a Trail.

## The pet case (show this one first)

| Template | Pain | Chain |
|---|---|---|
| **[content-repurposer](content-repurposer/)** | "I write one post and then reformat it five times" | RSS -> NEURO retelling -> text guard -> HITL in Telegram -> publish. **The 30-second demo trail.** |

## The five workers

| Template | Pain | Chain |
|---|---|---|
| **[competitor-page-watch](competitor-page-watch/)** («Дозор») | "I don't see what competitors do" | page changed -> NEURO explains -> one Telegram message |
| **[morning-briefing](morning-briefing/)** | "the morning starts with 10 tabs" | RSS + server + logs -> ONE briefing at 07:00 |
| **[github-issue-triage](github-issue-triage/)** | "issues rot in the backlog" | issues feed -> triage report -> HITL -> chat |
| **[forum-lead-harvesting](forum-lead-harvesting/)** | "leads drown in the forum noise" | Discourse latest -> qualification -> HITL -> chat |
| **[weekly-vps-audit](weekly-vps-audit/)** | "nobody audits the box until it burns" | net + logs + supply chain -> weekly audit note |

## What the templates deliberately do NOT do

- No new plugins — every step is a shipped, tested plugin action (feature freeze until 20 live users).
- No publish without a human verdict where the platform could ban you (HITL stays).
- No cloud keys required: set `LOCAL_LLM_BASE_URL` (Ollama) and every template above runs fully offline.
