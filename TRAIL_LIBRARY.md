# Trail Library

Every ready Trail in one place. **One install command each**, zero code.

> Platform APIs evolve — check the **Access** column in [PLUGINS.md](PLUGINS.md) before planning a Trail.

## 🐾 The pet case (show this first — 3 minutes to a working scenario)

### content-repurposer — «RSS → NEURO-пересказ → черновик → HITL в Telegram → публикация»

```bash
python3 scripts/template-install.py content-repurposer \
    --url http://127.0.0.1:8000/<your-hidden-admin-path> \
    --passphrase '<panel-passphrase>'
```

Then: enable `rss-reader`, `text-guard`, `telegram-approval`, `telegram-publisher`; paste your bot token; add the feed on the rss-reader page with this trail as its trigger. Every fresh item → ONE guarded draft → your phone → **Approve** → published. [Full setup](templates/content-repurposer/README.md) · the 30-second version: the GIF at the top of the README.

## The library

| # | Trail | The pain it closes | Install |
|---|---|---|---|
| 1 | [content-repurposer](templates/content-repurposer/) | one draft → every channel, human-approved | `python3 scripts/template-install.py content-repurposer --url ... --passphrase ...` |
| 2 | [competitor-page-watch](templates/competitor-page-watch/) («Дозор») | "I don't see what competitors do" | `... competitor-page-watch ...` |
| 3 | [github-issue-triage](templates/github-issue-triage/) | issues rot in the backlog | `... github-issue-triage ...` |
| 4 | [morning-briefing](templates/morning-briefing/) | the morning starts with 10 tabs | `... morning-briefing ...` |
| 5 | [forum-lead-harvesting](templates/forum-lead-harvesting/) | leads drown in forum noise | `... forum-lead-harvesting ...` |
| 6 | [weekly-vps-audit](templates/weekly-vps-audit/) | nobody audits the box until it burns | `... weekly-vps-audit ...` |

`...` = `--url http://127.0.0.1:8000/<admin-path> --passphrase '<pass>'`

## Two reference scenarios (the atoms every Trail is built from)

Documented with copy-paste JSON in the main repo's [RECIPES.md](https://github.com/TarelGo/tarelgo-aia/blob/main/RECIPES.md):

1. **Monitor & React** — a page changes → NEURO digests → text guard → ONE message.
2. **Content pipeline with HITL** — RSS in → NEURO drafts → guard → **you approve on the phone** → only then it publishes.

## Honest notes

- No new plugins during the feature freeze ([ROADMAP.md](ROADMAP.md)) — the library grows as templates and recipes only.
- Offline: set `LOCAL_LLM_BASE_URL` (Ollama/llama.cpp) and every Trail above runs without cloud keys.
- Trails that touch the world (publish, call, comment) keep a `wait_approval` gate. Silence never approves.
