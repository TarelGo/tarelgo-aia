# null1-core — the NULL1 flight deck (the entity-centric log viewer)
**Version:** 1.1.0 · **License:** MIT · **Author:** TarelGo

Every entity of TarelGo AIA carries ONE global identifier — its NULL1
(`NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C`, issued exactly once by
[temple](../temple)). And everything the pride does lands in
[tarelgo-logs](../tarelgo-logs) — one big greppable JSONL stream.

**null1-core is the deck built on top of that runway**: the per-entity
viewer and the retention manager. It answers the questions a human
actually asks at 3 AM:

- *what did NULL1-K7M2Q-… do today?* — `null1_logs` (the records + the
  «сущность → день → события» tree: entity → day → event kinds)
- *what is it doing right now?* — `null1_logs_tail` (the last records)
- *how sick is it?* — `null1_logs_summary` (errors, tool-calls, top
  errors, warn/error share, last activity)
- *what did it cost us in log space?* — `null1_gc_status` (usage vs the
  per-entity quota, the archive, the last cleanup)
- *can we safely clean that up?* — `null1_gc` (plan by default; apply
  needs `apply=true` AND `dry_run=false` explicitly)

## How it works (passive, like everything in the ecosystem)

The deck rides the kernel event bus and NEVER polls, NEVER calls the
network, NEVER blocks an emitter. It keeps ONE bounded SQLite deck
(`deck.db`, fs-jailed) of per-entity **capsules** — who (NULL1), when
(ts/day), what (kind), how loud (level), which Trail (run_id), plus a
short DLP-scrubbed message. The raw payloads stay in tarelgo-logs — the
JSONL remains the source of truth, the deck is the index a human reads.

| Event it listens to | What it records |
|---|---|
| `llm.call.*`, `tool.call.*`, `approval.*`, `plugin.*`, `agent.message.*`, `memory.*`, `rag.*` | capsules of kind `llm` / `tool` / `hitl` / `plugin` / `agent` / `memory` / `rag` |
| `custom.temple.sigil` | the identity: sigil ↔ agent_id ↔ class (upsert + **late-arrival backfill** of rows captured before the identity arrived) |
| `custom.temple.store / .denied / .import` | capsules of kind `temple` |
| `custom.security.injection`, `custom.dlp.finding`, `custom.limiter.exceeded` | capsules of kind `security_audit` — the **never-delete** family |
| `custom.logs.pruned` | capsules of kind `audit` — the cleanup notices of both gc crews |
| `plugin.loaded / .unloaded / .failed` | per-source health tracking |

Identity: NULL1s are issued ONLY by temple (`temple_sigil_issue` stays
the single source of uniqueness). The deck learns, never invents. An
unknown entity is recorded under `agent:…` and backfilled the moment
temple announces its NULL1.

## The NULL1 convention

Inside the code/API/DB the field is `sigil` and the value is always
`NULL1-…`. Everything a human sees — action output, errors, reports —
says NULL1 (`неверный формат NULL1: проверьте формат
NULL1-XXXXX-…`, never "invalid sigil"). The action names keep the stable
`null1_*` family.

## Retention classes (who lives longest)

| Class | Who | debug | info | warn | error |
|---|---|---|---|---|---|
| `CORE` | the kernel + the breeds of the pride (PRM = AIA, HNT = AIKI, ADV = NEURO) | 7d | 30d | 90d | **365d** |
| `PLUGIN` | the extended family (EXT, SQD, TRL) | 3d | 14d | 30d | 90d |
| `OTHER` | anyone the identity layer has not classified yet | 1d | 3d | 7d | 14d |

Per-entity quotas (`max_log_mb_per_sigil`, MB per class: CORE 512 /
PLUGIN 128 / OTHER 32): when ONE entity outgrows its quota, `null1_gc`
eats its oldest debug/info first (FIFO), then warn, then error — the
never-delete kinds are exempt and archived instead.

**Never deleted, only archived:** records of the
`never_delete_kinds` (default `security_audit,compliance_evidence`) are
NEVER removed by TTL, quota or eviction — they move into
`archive/<date>/<entity>.jsonl.gz` and live there (forever by default;
`archive_keep_days` is a deliberate admin cap). A forced attempt
(`force_protected=true`) refuses loudly — that refusal IS the audit
trail. Every applied pass also emits `custom.logs.pruned`, which
security-audit 1.2.1 journals next to everything else it guards.

## Actions

| Action | Answers | Notes |
|---|---|---|
| `null1_logs` | The records of one entity: filters `level`, `kind`, `period` / `hours`, `since`/`until`, `q` (text over capsules), `correlation` (the Trail), pagination `limit` (default 100, max 1000) / `offset` | + the `days` tree (entity → day → kinds) + machine `records` + human `text`. Without `sigil`/`agent_id` — the **overview**: who is in the deck at all |
| `null1_logs_tail` | The last N records of the entity (default 50, max 500) | `sigil` OR `agent_id` |
| `null1_logs_summary` | The period aggregate: errors, tool_calls, llm_calls, hitl, top_errors, warn_error_share, by_day, last_activity | patrol-friendly |
| `null1_logs_export` | A snapshot of the entity's logs into the fs-jailed `exports/` (`format`: jsonl \| md) | clean by construction: the capsules were scrubbed at write |
| `null1_gc` | The cleanup: TTL per class, per-entity quotas, protected kinds archived | **plan by default**; `apply=true` + `dry_run=false` to run; `force_protected` refuses |
| `null1_gc_status` | Deck size, expired estimate, quota offenders, archive stats, last gc, source health | the first thing to run when something feels off |

Every answer carries `health`: `{sources: {tarelgo-logs: up|down|failed|unknown}, degraded: bool}`. **If the recorder goes away the deck keeps serving its own index and reports DEGRADED** — a viewer that dies with its source is not a viewer.

## Permissions

| Permission | Value | Meaning |
|---|---|---|
| network | — | none. Zero calls, zero ports. |
| secrets | — | none. Nothing to leak. |
| fs | true | The plugin's private kernel-jailed data dir `data/plugins/null1-core/` (`deck.db`, `archive/<date>/*.jsonl.gz`, `exports/`). |
| config | 10 fields | See the manifest — all defaults follow the spec. |

## Recipes

### Morning check of one entity

```json
[
  {"act": "null1_logs_summary", "params": {"sigil": "NULL1-K7M2Q-K7M2Q-K7M2Q-K7M2Q-K7M2Q-3", "period": "24h"}},
  {"act": "notify_send", "params": {"channel": "telegram",
          "text": "NULL1-K7M2Q… за 24ч: ошибок {null1}/tool {tool_calls}"}}
]
```

### The daily cleanup (Patrol tree)

```json
{"op": "THEN", "items": [
  {"act": "null1_gc", "params": {}},
  {"act": "notify_send", "params": {"channel": "telegram",
          "text": "null1_gc plan: {null1.gc.expired_rows} expired, quota offenders: {null1.gc.quota_offenders}"}},
  {"act": "null1_gc", "params": {"apply": true, "dry_run": false}}
]}
```

## Honest limitations

- The deck holds **capsules**, not payloads: search the full text in
  tarelgo-logs (`log_search`), then drill into the entity here.
- Capsules are captured when the event fires: an entity whose NULL1 is
  announced AFTER its first records keeps those under `agent:…` until
  the identity event backfills them (it does, automatically).
- `null1_gc` has no scheduler (no threads, no cron): point a daily
  Patrol tree at it — the `gc_schedule` config records the intent.
- If the temple identity layer is not running at all, entities stay in
  class `OTHER` (the shortest retention) — fair: unidentified strangers
  expire first.
- Ships disabled (`default_on: false`): enable it on the Plugins page
  when the pride is big enough to need a deck.

## Budgets (v1.1 — the per-NULL1 hard-limits wave)

Every llm/tool/hitl movement on the bus is aggregated PER SIGIL into the
deck's bounded `usage` tables: tokens (the kernel reports one total per
call — the `tokens_in` / `tokens_out` columns exist for provider-level
detail and stay 0 until a provider reports the split), cost (config
`provider_prices`, USD per 1M tokens; an unpriced provider honestly costs
0), plus llm/tool/hitl counters.

Limits resolve per NULL1: `null1_limit_set` override → `class:CORE`
override → class default (`limit_defaults` config) → **0 = the limit is
off**. Three ceilings: `tokens_per_day`, `cost_per_month` (USD),
`tool_calls_per_min`. Periods roll with the calendar day/month — no cron,
no threads; a cleared deny emits `custom.null1.budget_reset`.

Enforcement (config `enforcement`):

- `soft` (default) — one alert per period: `custom.null1.limit_exceeded`
  + a journal warn. Never blocks.
- `hard` — null1-core maintains the atomic snapshot file
  `data/plugins/null1-core/budget_snapshot.json` (sigil → limits, deny,
  agent map); **resource-limiter 1.1** reads it in its hook chain and
  BLOCKS the next llm/tool call of an exhausted entity with
  `denied_by_null1_budget` — fail-closed, at the kernel, regardless of
  the limiter's own flag/block mode. `wait_approval` stays reachable:
  the human gate is always free.
- `off` — accounting only.

Actions: `null1_limit_set` / `null1_limit_get` / `null1_limit_check`
("would this call pass right now?") / `null1_usage` / `null1_report` /
`null1_top`. No plugin-to-plugin imports anywhere: the only contract
between null1-core and the limiter is the snapshot file (atomic
tmp+rename, torn reads impossible).
