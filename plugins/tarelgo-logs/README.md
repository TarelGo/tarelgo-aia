# TarelGo Logs v1.2 — the pride's flight recorder

**Version:** 1.2.1 · **License:** MIT · **Author:** TarelGo

**TarelGo Logs** gives the pride a memory it can grep — and since v1.2 it
records EVERYTHING, not only what trees choose to write. One rotated
JSONL stream holds both kinds of records:

![tarelgo-logs — plugin card in the TarelGo AIA admin panel](../../docs/screenshots/plugins/tarelgo-logs.png)


- **explicit** — written by trees via `log_event` / `log_mark` (what you
  chose to remember), and
- **captured** (v1.2) — written automatically by the kernel event bus
  subscription: every LLM call (provider, tokens, duration, failures,
  blocks), every tool/action call, every HITL approval, NEURO chat
  messages and the plugin lifecycle.

```json
{"ts": "2026-12-15T10:41:07", "level": "info", "tag": "discourse",
 "agent": "Writer-01", "run_id": 42, "msg": "posted reply to topic 118"}
{"ts": "2026-12-15T10:41:09", "level": "info", "tag": "bus",
 "agent": "Writer-01", "run_id": 42, "ev": "tool.call.finished",
 "msg": "tool call finished: discourse_post_reply — posted #2141",
 "data": {"action": "discourse_post_reply", "agent_id": "3", "run_id": 42,
          "task_id": "7", "source": "task"}}
```

Why a file and not the journal alone: the file survives DB cleanup, is
greppable with plain `jq` / `grep` over SSH, is cheap to rotate, and —
most importantly — **trees themselves can read it back** and reason over
it (NEURO summaries, Telegram alerts, daily digests into Discourse).
With bus capture the trees can now also read what the KERNEL did: which
provider answered, how many tokens a run burned, which action failed and
why.

## Capture modes (v1.2)

| `capture` | What lands in the log |
|---|---|
| `all` (default) | Every subscribed kernel event: LLM + tool calls (started/finished/failed/blocked), approvals, NEURO messages, plugin load/unload/fail. Recommended while testing. |
| `errors` | Only failed/blocked calls and plugin failures — the quiet production setting. |
| `off` | Only explicit tree records (v1.1 behaviour). |

Changing `capture` applies on plugin reload. The `level` config filters
what is written — explicit records AND bus records alike (`level=warn`
means "only warn/error", whatever the source). Captured records are
tagged `bus`, carry the event name in `ev`, and every payload field is
truncated to `capture_max_chars` (default 400) — big prompts become
stubs, the file stays greppable.

## Actions

| Action | Params | Result |
|---|---|---|
| `log_event` | `level` (debug/info/warn/error), `tag`, `message` (`{text}` interpolated) | one explicit JSONL record |
| `log_mark` | `message` | convenience milestone: info level, `mark` tag |
| `log_tail` | `n` (default 20, max 200), `min_level`, `tag` | `{logs.text}`, `{logs.count}` — explicit + captured records together |
| `log_search` (v1.2) | `q` (REQUIRED substring, matched against msg/tag/agent/event), `hours` (0 = all), `min_level`, `tag`, `agent`, `run_id`, `n` (max hits, default 50), `context` (0–5 neighbouring records per hit) | `{logs.hits}` = `{text, count, query, matches}` |
| `log_stats` | — | `{logs.stats}` = total, by_level, top_tags, files |
| `log_digest` | `hours` (1–168, default 24), `min_level`, `tag`, `max_chars` (200–4000), `max_lines` (0–50), `title` | `{logs.digest}` = `{text, count, hours, by_level, top_tags}` — the compact daily report |
| `log_export` (v1.2) | `name` (REQUIRED, 1–32 chars of a-z 0-9 _ -), `hours` (default 24, 0 = all), `min_level`, `tag`, `agent`, `run_id`, `q` | `{logs.export}` = `{file, count, bytes}` — a plain JSONL snapshot OUTSIDE the rotation |
| `log_health` (v1.2) | — | `{logs.health}` = files/bytes, events_seen, errors/warns in the last 24h, `last_error` record, bus counters, capture/level settings, `healthy` |
| `log_wipe` (v1.2) | `confirm` (must be `"yes"`) | archives everything into `archive-<ts>.jsonl`, then clears the stream -> `{logs.wipe}` = `{archived, file}`; refuses without the confirmation |

Every explicit record carries `ts`, `level`, `tag`, `agent`, `run_id`
(taken from the run context) and the message (capped at 2 000 chars).
Captured records additionally carry `ev` (the kernel event name) and
`data` (the capped payload).

## Permissions

| Permission | Value | Meaning |
|---|---|---|
| `network` | `[]` | No network. Nothing dials out. |
| `secrets` | `[]` | No secrets. Nothing to leak. |
| `fs` | true | The plugin's **private** kernel-jailed data dir `data/plugins/tarelgo-logs/` — and nothing else. A tree cannot name a file: the layout (`events.jsonl`, `events.N.jsonl`, `export-*.jsonl`, `archive-*.jsonl`) is fixed by the plugin, and export/archive names are regex-checked. |
| `config` | 7 fields | See below. |

## Config (Plugins page)

- **level** — minimum level to *write* (default `info`). Set `debug`
  while testing a tree, back to `info` in production.
- **capture** — kernel event capture: `all` / `errors` / `off`
  (default `all`). Apply with a plugin reload.
- **capture_max_chars** — truncation cap per captured field (default
  400, 80–4000).
- **source** — default tag when a tree passes none (default `aia`).
  Bus records are tagged `bus`.
- **max_file_mb** — rotate `events.jsonl` past this size (default `5`).
- **max_files** — rotated files in the active window, 1–9 (default `3`).
  The newest file always stays bounded.
- **archive_keep** — `0` (default) = the rotation that falls out of the
  window is moved into the fs-jailed `archive/` directory
  (`events-<timestamp>.jsonl`) and **never deleted**. A positive number
  is a deliberate cap: the oldest archives beyond it are deleted.
- **echo_bell** — `1` also mirrors every EXPLICIT record into the
  dashboard event bell. Bus records never ring the bell — the bell is
  for surprises, the file is for history.

## Recipes

### Full-trace test session (v1.2)

Testing a tree? Leave `level=debug`, `capture=all`, run the tree, then
ask for the whole story of that run — every action call, every LLM
answer, every refusal, in order:

```json
[
  {"act": "log_search", "params": {"q": "run", "run_id": 42,
         "n": 100, "context": 1}},
  {"act": "notify_send", "params": {"channel": "telegram",
          "text": "Run 42 trace:\n{logs.hits.text}"}}
]
```

The health check is the first thing to run after a suspicious silence:

```json
{"act": "log_health", "params": {}}
```

`{logs.health.last_error}` is the last error record with ts, tag and
message — usually all you need before you even open the panel.

### Find yesterday's failures and export them

```json
[
  {"act": "log_search", "params": {"q": "failed", "hours": 24,
         "min_level": "warn", "n": 100}},
  {"act": "log_export", "params": {"hours": 24, "min_level": "warn",
          "name": "failures-2026-12-15"}}
]
```

Then over SSH: `data/plugins/tarelgo-logs/export-failures-2026-12-15.jsonl`.

### Milestones inside a publishing tree

```json
[
  {"act": "log_mark",  "params": {"message": "draft ready"}},
  {"act": "discourse_post_reply", "params": {}},
  {"act": "log_event", "params": {"tag": "discourse", "level": "info",
                                  "message": "reply posted"}}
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

Window: 2026-12-15T08:00 .. 2026-12-15T19:40 (last 24h) — 214 event(s) [info=201, warn=9, error=4]
Top tags: bus:142, patrol:31, discourse:22

Notable (warn/error):
  2026-12-15T13:22:10 WARN  [bus] LLM call blocked by 'prompt-injection-guard': injection score 0.94
  2026-12-15T18:03:44 ERROR [bus] tool call FAILED: discourse_post_reply — 403
```

A calm window renders as `Nothing logged in the last 24h — the pride is
calm (or the log level eats it).` — silence is also a report.

### Clean slate between test sessions

```json
{"act": "log_wipe", "params": {"confirm": "yes"}}
```

The whole stream (active + rotations) is glued into one chronological
`archive-<ts>.jsonl` first — a wipe never destroys evidence, it archives
and starts fresh.

On the VPS:

```bash
jq -c 'select(.level=="error")' data/plugins/tarelgo-logs/events.jsonl
jq -c 'select(.ev=="llm.call.failed")' data/plugins/tarelgo-logs/events*.jsonl
```

## Honest limitations (v1.2)

- Changing `capture` needs a plugin reload (the manifest declares the
  subscriptions; the bus is not re-wired mid-flight). `level` and
  `capture_max_chars` apply immediately.
- Levels filter **writing**; read-side actions filter independently
  (`min_level` on `log_tail` / `log_search` / `log_export` /
  `log_digest`).
- `log_tail` scans at most the last 256 KB per file; `log_search`,
  `log_stats`, `log_export`, `log_health` and `log_digest` scan at most
  1 MB per file — counting is approximate for huge rotated archives by
  design; use `jq` on the VPS for full archaeology.
- Time-window actions (search with `hours`, export, digest, health) skip
  records with an unparseable timestamp — silence beats a wrong count.
- Rotation happens on write, one level deep shift (`events.1` →
  `events.2` …), no compression — that is what the Cleanup page is for.
  Exports and archives are outside the rotation: delete them yourself
  when they have served their purpose.
- `log_wipe` archives before it clears, but the archive is also just a
  file in the same dir — download it first if the VPS is tight on disk.
- The bus capture subscribes to the kernel event catalogue of this
  version (including the reserved `memory.*` / `rag.*` names, which have
  no emitters yet — the moment a future kernel starts emitting them,
  this recorder already listens). Events the kernel adds later will not
  appear until the manifest is updated — that is the price of an
  auditable declaration.
- No ship-out (no syslog/webhook sink): pair `log_export` + a publisher
  if you want records shipped elsewhere — the TarelGo ecosystem reads
  this file through AIA itself.
