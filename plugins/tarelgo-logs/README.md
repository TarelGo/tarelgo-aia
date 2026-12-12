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
| `log_digest` (v1.1) | `hours` (1–168, default 24), `min_level`, `tag`, `max_chars` (200–4000, default 1500), `max_lines` (0–50, default 10), `title` | `{logs.digest}` = `{text, count, hours, by_level, top_tags}` — a compact, chat-sized report |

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

### Daily report to Discourse (v1.1)

`log_digest` + the kernel's `discourse_post_reply` (v0.4.1) turn a scheduled
patrol task into a self-reporting pride: the digest is composed locally,
published through your Gate AI connect, and Discourse never sees a duplicate
(idempotency is the kernel's). Bind the task to the agent that holds the
Gate AI connect, then:

```json
{"op": "THEN", "items": [
  {"act": "log_digest", "params": {"hours": 24,
          "title": "TarelGo AIA — daily pride report"}},
  {"act": "discourse_post_reply", "params": {"topic_id": "42",
          "text": "{logs.digest.text}", "max_per_day": 1}}
]}
```

Sample output (exactly what lands in the topic):

```text
TarelGo AIA — daily pride report

Window: 2026-12-12T08:00 .. 2026-12-12T19:40 (last 24h) — 14 event(s) [info=11, warn=2, error=1]
Top tags: patrol:6, discourse:4, mcp:3

Notable (warn/error):
  2026-12-12T13:22:10 WARN  [mcp] tool 'search' slow once (4.1s)
  2026-12-12T18:03:44 ERROR [discourse] post refused: 403
```

A calm window renders as `Nothing logged in the last 24h — the pride is
calm (or the log level eats it).` — silence is also a report.

On the VPS:

```bash
jq -c 'select(.level=="error")' data/plugins/tarelgo-logs/events.jsonl
```

## Honest limitations (v1.1)

- Levels filter **writing**; `log_tail` / `log_digest`'s `min_level` filters
  *reading*.
- `log_tail` / `log_stats` / `log_digest` scan at most the last 256 KB per
  file (stats and digest 1 MB) — counting is approximate for huge rotated
  archives by design; use `jq` on the VPS for full archaeology.
- The digest window uses the `ts` stamps inside the records; a record with
  a broken/unparseable timestamp never enters a window (fail-safe: silence
  beats a wrong count).
- Rotation happens on write, one level deep shift (`events.1` → `events.2`
  …), no compression — that is what the Cleanup page is for.
- No ship-out (no syslog/webhook sink): pair `log_tail` with
  `telegram_send` / `webhook`-style actions if you want remote tails —
  the TarelGo ecosystem reads this file through AIA itself.
