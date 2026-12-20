# Morning Briefing

**RSS + server health + 24h logs -> ONE compact Telegram briefing, every morning.**
The daily answer to "what happened while I slept" — three sources, one message, zero noise. The criterion of the pack: it installs with one command and is still working through 24 hours later.

## Install (one command)

```bash
python3 scripts/template-install.py morning-briefing \
    --url http://127.0.0.1:8000/<your-hidden-admin-path> \
    --passphrase '<panel-passphrase>'
```

## Setup (3 minutes)

1. Enable **rss-reader**, **net-doctor**, **tarelgo-logs**, **text-guard**, **notify-hub**.
2. Put your Telegram channel into notify-hub's `channels_json`.
3. On the rss-reader page name your feed `news` (the id the task references), or edit the `feed` param in the task.
4. Bind the `Build the briefing` task in **Patrol**: window `07:00-08:00`, 1 run/day, all days.
5. Tomorrow at 07:00 the briefing arrives. Silence means all-calm — the digest says so in one line instead of vanishing.

## Files

| File | What it is |
|---|---|
| `template.yaml` | the panel-importable agent (`Morning Briefing`, breed NEURO) |
| `trail.json` | the bare tree |

## Offline mode

With `LOCAL_LLM_BASE_URL` set (Ollama/llama.cpp — see the main README "Offline mode") this briefing needs **zero cloud keys**: rss/net/logs are all local reads, and NEURO runs on your own box.

## Honest notes

- The mail slice: enable **courier** with `mail_digest_send: true` and its digest rides notify-hub directly (courier owns its HITL rules); the LLM merge above covers RSS/server/logs only.
- `rss_poll` with `fresh_only: true` marks items seen — the briefing never repeats yesterday's news.
