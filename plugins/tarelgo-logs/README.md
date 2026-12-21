# TarelGo Logs v1.3 — the pride's flight recorder, now with a search engine

**Version:** 1.3.1 · **License:** MIT · **Author:** TarelGo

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

## What's new in v1.3

- **FTS5 search accelerator.** Every record also lands in a local SQLite
  full-text index (`logs_fts.db`, fs-jailed). The JSONL file stays the
  byte-stable source of truth; the index makes `log_search` instant over
  the FULL retained corpus — the active window, the rotated files AND
  the `.gz` archives. A system without FTS5 silently falls back to the
  v1.2 linear scan; `log_reindex` rebuilds the index from the files at
  any time (after a crash, an edit, an upgrade).
- **sigil + kind on every record.** The writer's NULL1 (`"sigil":
  "NULL1-K7M2Q-…"`, resolved passively from the `custom.temple.sigil`
  identity events — zero polling, empty while unknown) and the event
  kind (`llm / tool / hitl / temple / audit / plugin / agent / memory /
  rag / tree`) ride on every line — the whole pack can correlate logs
  per entity now. Every read-side filter accepts `sigil` and `kind`.
- **Retention + GC.** `log_gc` applies TTL policies per level (config
  `retention`, the defaults are 3d/14d/30d/90d), compacts the surviving
  history into `archive/<name>.jsonl.gz`, enforces the `max_total_mb`
  quota (the OLDEST debug/info go first, FIFO, error last) and honors
  `never_delete_kinds`: **security_audit and compliance_evidence records
  are NEVER deleted — only archived**; a forced attempt (`
  force_protected=true`) is refused loudly. A gc that answers "yes" to a
  stray call would be a gc that deletes evidence: the plan is the
  default, applying needs `apply=true` AND `dry_run=false` explicitly.
  Every applied pass emits `custom.logs.pruned` (security-audit 1.2.1
  journals it) and writes its own audit record.
- **The reading deck.** `log_group_by` (counts per NULL1 / kind / level /
  day / tag / agent), `log_summary` (top errors, top entities, warn/error
  share), `log_context` (the whole Trail of one run, start to end),
  `log_follow` (cursor `tail -f` for panels — polling, no threads).

For the entity-centric VIEW over the same logs — per-NULL1 trees,
summaries and per-entity retention — see [null1-core](../null1-core).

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

Common read-side filters (v1.3): `hours` (0 = all) or `period`
(`24h` / `7d` / `30d` / `2w`), `since` / `until` (`YYYY-MM-DD[THH:MM:SS]`),
`min_level`, `tag`, `agent`, `sigil` (a NULL1), `kind`, `correlation`
(the run_id).

| Action | Params | Result |
|---|---|---|
| `log_event` | `level`, `tag`, `kind` (optional), `sigil` (optional), `message` (`{text}` interpolated) | one explicit JSONL record + index row |
| `log_mark` | `message` | convenience milestone: info level, `mark` tag |
| `log_tail` | `n` (default 20, max 200) + common filters | `{logs.text}`, `{logs.count}` |
| `log_search` | `q` (REQUIRED), `limit` (default 100, max 1000), `offset` (pages BACK from the newest match) + common filters | `{logs.hits}` = `{text, count, total, offset, engine, matches}` — `engine` is `fts5` or `scan` |
| `log_group_by` (v1.3) | `by` = sigil\|kind\|level\|day\|tag\|agent, `hours` (default 24) + filters | `{logs.groups}` = counts (+bytes) per bucket |
| `log_summary` (v1.3) | `hours`/`period` (default 24h) + filters | `{logs.summary}` = by_level/by_kind/by_day, tool/llm/hitl counts, top_errors, top_entities (NULL1), warn_error_share, last_activity |
| `log_context` (v1.3) | `correlation` (REQUIRED — the run_id / Trail), `n` (max 500) | `{logs.context}` = the whole run, chronological, active window + archives |
| `log_follow` (v1.3) | `since` (a ts or index rowid), `n` (max 200) | `{logs.follow}` = `{records, next_since, has_more}` — poll it, `tail -f` without threads |
| `log_stats` | — | `{logs.stats}` = total, by_level, top_tags, files, oldest/newest, expired estimate, `fts` status, archive size, quota status |
| `log_digest` | `hours` (1–168, default 24), `min_level`, `tag`, `max_chars`, `max_lines`, `title` | `{logs.digest}` — the compact daily report |
| `log_export` | `name` (REQUIRED), `format` = jsonl\|md\|csv (default jsonl), `hours` (default 24) + filters | `{logs.export}` = `{file, count, bytes, format, scrubbed}` — DLP-scrubbed by default (`export_scrub`) |
| `log_health` | — | `{logs.health}` = files/bytes, errors/warns 24h, `last_error`, bus counters, `fts` status, identity map size, `last_gc`, `healthy` |
| `log_gc` (v1.3) | `apply` + `dry_run` (both explicit to run; default = plan), `force_protected` (refuses) | `{logs.gc}` = the plan / the applied result: files touched, removed by level, quota-pruned, protected kept |
| `log_reindex` (v1.3) | — | `{logs.reindex}` = rebuilds the FTS5 index from every file — the healing tool |
| `log_wipe` | `confirm` (must be `"yes"`) | archives everything into `archive-<ts>.jsonl` (index rows retagged), then clears the stream -> `{logs.wipe}` |

Every explicit record carries `ts`, `level`, `tag`, `agent`, `sigil`,
`kind`, `run_id` and the message (capped at 2 000 chars). Captured
records additionally carry `ev` (the kernel event name) and `data` (the
capped payload). The search matches msg / tag / agent / NULL1 / event
name; each whitespace word is a quoted phrase (implicit AND), a trailing
`*` is a prefix query (`discourse*`).

## Permissions

| Permission | Value | Meaning |
|---|---|---|
| `network` | `[]` | No network. Nothing dials out. |
| `secrets` | `[]` | No secrets. Nothing to leak. |
| `fs` | true | The plugin's **private** kernel-jailed data dir `data/plugins/tarelgo-logs/` — and nothing else. A tree cannot name a file: the layout (`events.jsonl`, `events.N.jsonl`, `export-*.jsonl`, `archive-*.jsonl`) is fixed by the plugin, and export/archive names are regex-checked. |
| `config` | 16 fields | See below. |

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
- **fts_index** (v1.3) — `1` (default) = every record also lands in the
  fs-jailed `logs_fts.db` full-text index; `log_search` runs over the
  full corpus instantly. `0` (or a system SQLite without FTS5) = the
  linear scan over the active window. The JSONL is always the source of
  truth; `log_reindex` rebuilds on demand.
- **fts_db_path** (v1.3) — the index file name (default `logs_fts.db`),
  pinned inside the plugin's data dir.
- **retention** (v1.3) — TTL per level for `log_gc`, JSON:
  `{"debug": "3d", "info": "14d", "warn": "30d", "error": "90d"}`.
  `"12h"`, `"2w"`, `"never"` are valid values.
- **max_total_mb** (v1.3) — the corpus budget (default `512`). Beyond
  it, gc prunes the OLDEST debug/info first (FIFO), error last.
- **never_delete_kinds** (v1.3) — comma-separated kinds gc must never
  delete (default `security_audit,compliance_evidence`): they are
  archived into `.gz` instead.
- **archive_keep_days** (v1.3) — days to keep gc `.gz` archives
  (`0` = forever, the default).
- **gc_default_dry_run** (v1.3) — `1` (default) = `log_gc` plans and
  touches nothing until `apply=true` AND `dry_run=false` are passed
  explicitly.
- **gc_schedule** (v1.3) — the documented intent for Patrol trees
  (default `0 3 * * *`): the plugin has no threads and no cron — point a
  daily patrol at `log_gc` once a day.
- **export_scrub** (v1.3) — `1` (default) = exports mask obvious
  secrets/PII (emails, phones, tokens, cards). The raw JSONL files are
  never rewritten.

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

### The weekly cleanup (Patrol tree, v1.3)

```json
{"op": "THEN", "items": [
  {"act": "log_gc",   "params": {}},
  {"act": "notify_send", "params": {"channel": "telegram",
           "text": "GC plan: {logs.gc.removed} record(s) expired,\n{logs.gc.files}"}}
]}
```

Read the plan, and when it looks right flip the two flags:

```json
{"act": "log_gc", "params": {"apply": true, "dry_run": false}}
```

What gc actually does, in order: TTL per level (debug goes first, error
lives longest); the survivors compact into `archive/<name>.jsonl.gz`;
the `max_total_mb` quota prunes the oldest debug/info FIFO; the
`security_audit` / `compliance_evidence` records move into the archive
UNTOUCHED — never deleted, and every applied pass is journaled by
security-audit. After the pass, `log_stats` shows what is where
(`{logs.stats.archive}`, `{logs.stats.expired_estimate}`), and
`log_search` still finds the archived records through the index — the
search hits are marked `(archived:<file>)`.

On the VPS:

```bash
jq -c 'select(.level=="error")' data/plugins/tarelgo-logs/events.jsonl
jq -c 'select(.ev=="llm.call.failed")' data/plugins/tarelgo-logs/events*.jsonl
```

## Honest limitations (v1.3)

- Changing `capture` needs a plugin reload (the manifest declares the
  subscriptions; the bus is not re-wired mid-flight). `level` and
  `capture_max_chars` apply immediately.
- Levels filter **writing**; read-side actions filter independently
  (`min_level` on `log_tail` / `log_search` / `log_export` /
  `log_digest`).
- With the FTS5 accelerator the search covers the full corpus (files +
  `.gz` archives); the linear-scan fallback (no FTS5) scans at most the
  last 1 MB per file and does NOT see the archives — the scan engine is
  named in every answer (`engine: scan`). `log_tail` always scans the
  last 256 KB per file; counting is approximate for huge archives by
  design.
- The index is an accelerator, not a second truth: a crash between the
  file append and the index insert leaves a record findable by `jq` but
  missing from `log_search` until `log_reindex` rebuilds. The rebuild
  walks the files, so it heals anything.
- Time-window actions skip records with an unparseable timestamp —
  silence beats a wrong count. gc keeps undated records too (it deletes
  only what it can date).
- Rotation happens on write, one level deep shift (`events.1` →
  `events.2` …). Exports are outside the rotation and outside gc: delete
  them yourself when they have served their purpose.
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
