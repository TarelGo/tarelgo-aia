# TarelGo Logs — extended structured logging for the pride

**TarelGo Logs** gives the pride a memory it can grep. Every important
event — milestones, counters, checkpoints, patrol verdicts, ecosystem
handoffs — becomes one structured JSONL line on disk:

```json
{"ts": "2026-12-12T10:41:07", "level": "info", "tag": "discourse",
 "agent": "Writer-01", "run_id": 42, "msg": "posted reply to topic 118"}
```

Why a file and not the journal alone: the file survives DB cleanup, is
greppable with plain `jq` / `grep` over SSH, is cheap to rotate, and —
most importantly — **trees themselves can read it back** and reason over
it (NEURO summaries, Telegram alerts, weekly digests into Discourse).

## Actions

| Action | Params | Result |
|---|---|---|
| `log_event` | `level` (debug/info/warn/error), `tag`, `message` (`{text}` interpolated) | one JSONL event appended |
| `log_mark` | `message` | convenience milestone: info level, `mark` tag |
| `log_tail` | `n` (default 20, max 200), `min_level`, `tag` | `{logs.text}`, `{logs.count}` |
| `log_stats` | — | `{logs.stats}` = total, by_level, top_tags, files |

Every event carries `ts`, `level`, `tag`, `agent`, `run_id` (taken from
the run context) and the message (capped at 2 000 chars).

## Permissions

| Permission | Value | Meaning |
|---|---|---|
| `network` | `[]` | No network. Nothing dials out. |
| `secrets` | `[]` | No secrets. Nothing to leak. |
| `fs` | true | The plugin's **private** kernel-jailed data dir `data/plugins/tarelgo-logs/` — and nothing else. A tree cannot name a file: the layout (`events.jsonl` + `events.N.jsonl` rotations) is fixed by the plugin. |
| `config` | 5 fields | See below. |

## Config (Plugins page)

- **level** — minimum level to *write* (default `info`). Set `debug` while
  testing a tree, back to `info` in production.
- **source** — default tag when a tree passes none (default `aia`).
- **max_file_mb** — rotate `events.jsonl` past this size (default `5`).
- **max_files** — rotated files to keep, 1–9 (default `3`). Oldest is
  dropped: a chatty pride can never fill the VPS disk.
- **echo_bell** — `1` also mirrors every written event into the dashboard
  event bell. Off by default — the bell is for surprises, the file is for
  history.

## Recipes

Milestones inside a publishing tree:

```json
[
  {"act": "log_mark",  "params": {"message": "draft ready"}},
  {"act": "discourse_post_reply", "params": {}},
  {"act": "log_event", "params": {"tag": "discourse", "level": "info",
                                  "message": "reply posted"}}
]
```

Weekly digest by NEURO:

```json
[
  {"act": "log_tail", "params": {"n": 100, "min_level": "warn"}},
  {"act": "llm", "params": {"prompt": "Summarize these ops events:\n{logs.text}"}},
  {"act": "log_event", "params": {"tag": "digest", "message": "{text}"}}
]
```

On the VPS:

```bash
jq -c 'select(.level=="error")' data/plugins/tarelgo-logs/events.jsonl
```

## Honest limitations (v1)

- Levels filter **writing**; `log_tail`'s `min_level` filters *reading*.
- `log_tail` / `log_stats` scan at most the last 256 KB per file (stats
  1 MB) — counting is approximate for huge rotated archives by design;
  use `jq` on the VPS for full archaeology.
- Rotation happens on write, one level deep shift (`events.1` → `events.2`
  …), no compression — that is what the Cleanup page is for.
- No ship-out (no syslog/webhook sink): pair `log_tail` with
  `telegram_send` / `webhook`-style actions if you want remote tails —
  the TarelGo ecosystem reads this file through AIA itself.
