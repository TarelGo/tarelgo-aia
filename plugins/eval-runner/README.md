# eval-runner — Trial (the eval harness)

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

![status: bundled plugin](https://img.shields.io/badge/tarelgo_aia-bundled_plugin-blue)

**Trial** answers the one question every prompt, model or plugin change begs:
**did it get BETTER or WORSE?** It replays "golden" cases (an input trail +
a pass criterion) through the REAL TarelGo AIA interpreter, scores the
outputs with judges, compares two runs into a flip table, and prints a
report — with an honest `config_changed` flag when the experiment itself
was altered between runs.

- Display name: **Trial / Испытание**
- Type: plugin, Plugin API **>= 2.1** (kernel untouched, zero core changes)
- Storage: own SQLite store **`data/plugins/eval-runner/evals.db`** inside
  the kernel fs jail (the plugin owns the file; no secrets are ever stored
  in it)
- License: MIT
- Ships **disabled** — enable it on the Plugins page when you need it
- CLI: `scripts/tarelgo eval run | compare | report | list | status |
  create | add-case | baseline | cancel | cases`

---

## Table of contents

1. [The 60-second story](#the-60-second-story)
2. [Why the harness runs the real interpreter](#why-the-harness-runs-the-real-interpreter)
3. [Actions (Action Tree surface)](#actions-action-tree-surface)
4. [Case format](#case-format)
5. [Judges](#judges)
6. [Run lifecycle](#run-lifecycle)
7. [Config snapshot & `config_changed`](#config-snapshot--config_changed)
8. [compare: the flip table](#compare-the-flip-table)
9. [Reports](#reports)
10. [The separate eval budget](#the-separate-eval-budget)
11. [Security model](#security-model)
12. [Configuration (Plugins page)](#configuration-plugins-page)
13. [CLI](#cli)
14. [Permissions table](#permissions-table)
15. [Worked example: create → run → compare → see the regression](#worked-example-create--run--compare--see-the-regression)
16. [Honest limitations (v1.0)](#honest-limitations-v10)
17. [Tests](#tests)

---

## The 60-second story

```text
eval.create      → make a suite ("triage_tickets_v1", threshold 0.9)
eval.add_case    → add golden cases (input trail + judge + weight)
eval.run         → async: every enabled case goes through the REAL
                   interpreter, a judge scores the output, budget accrues
eval.status      → poll the run
eval.compare     → run A vs run B: flip table + deltas + config_changed
eval.report      → Markdown (for you) + JSON (for CI) in the plugin jail
eval.set_baseline→ pin a PASS run; compare() defaults to it
eval.cancel      → stop a running run between cases
```

Everything lands in the audit journal (`audit.jsonl` in the plugin jail),
the kernel event bell, and the event bus (`custom.evalrunner.*`).

## Why the harness runs the real interpreter

A benchmark that runs a *simulation* of your agent measures the simulation.
Trial executes every case through **`aia.engine.tree.execute` with the
production `run_action`** — the same interpreter, the same hook chain (the
prompt-injection-guard still screens every action param), the same provider
OR-chain as any production run. Nothing is faked.

It deliberately does **not** go through `ctx.tasks_submit` (the API 1.3
door): that door burns the agent's daily run limit, pollutes the kernel
task list with benchmark rows, and exposes no output text (`tasks_status`
returns timing only) — a judge could never see the answer. The eval worker
is a plugin-owned thread and accounts its own spend in the separate eval
budget, so **evals never consume the working agents' quotas**.

## Actions (Action Tree surface)

| Action | Params (main ones) | Returns in the detail |
|---|---|---|
| `eval_create` | `eval_id`, `name`, `description`, `threshold`, `max_error_rate`, `min_cases` | `{ok, eval_id, threshold, ...}` |
| `eval_add_case` | `eval_id`, `input`, `judge`, `weight`, `side_effect`, `tags` — or `cases: [...]` batch | `{ok, added, cases_enabled}` |
| `eval_list` | `eval_id` (optional) | suites / one suite's cases + recent runs |
| `eval_run` | `eval_id`, `dry_run?`, `note?`, `by?` | `{ok, run_id, status: "running", config}` — async, poll `eval_status` |
| `eval_status` | `run_id` | `{ok, run, results[]}` |
| `eval_compare` | `run_a`, `run_b?` (default: the suite baseline) | the flip-table JSON (§8) |
| `eval_report` | `run_id` | `{ok, md_path, json_path, markdown}` |
| `eval_set_baseline` | `eval_id`, `run_id` | `{ok, baseline_run_id}` |
| `eval_cancel` | `run_id` | `{ok, cancel_requested}` |

Every action also writes `facts["evals"]` into the run context, so trees
can interpolate `{evals.run_id}`, `{evals.verdict}`, `{evals.report_md}`…
Plugin actions never raise; failures come back as `(False, reason)`.

## Case format

A case = **input** (what to run) + **judge** (what counts as correct) +
weight / flags. Both accept an object or a JSON string.

```json
{
  "input": {
    "prompt": "You are the support triage. Answer in one line: ИТОГО: <sum>",
    "agent_id": 3
  },
  "judge": {"type": "regex", "pattern": "^ИТОГО:\\s*\\d+[.,]\\d{2}$"},
  "weight": 1.0,
  "side_effect": 0,
  "tags": "billing,smoke",
  "enabled": 1,
  "sort_order": 0
}
```

- `input.prompt` is shorthand for the production draft path — the harness
  builds `THEN[generate_text{prompt}]` for you.
- `input.tree` is a **full action tree** (validated by the kernel before
  execution): multi-step trails, `IF`/`XOR` branches, `store`, reads —
  anything production runs.
- `input.agent_id` (optional) supplies that agent's persona to the draft —
  same as production trees get.
- `side_effect: 1` marks a case that would touch the outside world
  (publishers, posts). See the [dry-run rules](#security-model).

The judged text is, in order: the LLM draft (`llm_output`) if the trail
produced one — else the trail's final action detail when the trail
succeeded — otherwise the case ends `ERROR` (a trail that failed without
producing anything is an infrastructure problem, not a judgment call).

## Judges

Deterministic judges are the default; `llm_judge` is for the cases where
no string comparison can decide.

| Type | Spec | Semantics |
|---|---|---|
| `exact` | `{"expected": "ИТОГО: 100.00", "ci": true}` | trim + whitespace collapse + lower-case (`"ci": false` disables lower-casing) |
| `contains` | `{"must": ["итого", "сумма"], "must_not": ["не могу"]}` | all `must` present, no `must_not` present |
| `regex` | `{"pattern": "^ИТОГО:\\s*\\d+[.,]\\d{2}$"}` | `re.search` |
| `json_schema` | `{"schema": {...}}` | dependency-free subset: `type`, `required`, `properties`, `items`, `enum` |
| `llm_judge` | `{"rubric": "...", "model": null, "pass_threshold": 0.7}` | see below |

**llm_judge rules:**

- `model: null` → the judge model comes from the **run snapshot**
  (`judge_model` config) — it never floats between runs. A case may pin
  its own `model`, but that pin is then frozen into the snapshot of the
  run that used it.
- The judge call pins `temperature: 0` and answers with strict JSON
  `{"score": 0.0..1.0, "rationale": "..."}`; unparseable answers are
  retried, then the case ends `judge_error`.
- **Borderline scores (0.6–0.8) are re-judged** up to `judge_retries`
  (default 3) attempts and the **median** wins — one shaky verdict cannot
  flip a case. `retries_used` is stored per case, and compare() warns
  about unstable cases.
- The judge rides the kernel provider chain's credentials (nothing is
  duplicated in the plugin) — its tokens are counted into the case's
  token/cost estimates and the eval budget.

## Run lifecycle

1. Pre-checks (synchronous, in `eval_run`): suite active, enabled cases ≥
   `min_cases`, no other run in flight for this suite, eval budget not
   exhausted. Dry-run additionally requires the `allow_dry_run` switch.
2. The **config snapshot** (§7) is pinned into the run row; the run status
   is `running`. `eval_run` returns immediately — plugin actions have a
   hard 20-second kernel timeout, the suite itself must not live there.
3. A plugin-owned worker thread walks the enabled cases (`sort_order`,
   then id). Between cases it checks the cancel flag and the budget —
   cancellation and budget exhaustion are **graceful** (`cancelled`), a
   hung case is **abandoned** (per-case wall-clock timeout → `ERROR
   case_timeout`).
4. Each case: injection gate → (dry-run guard) → real execution → judge →
   one `eval_results` row (verdict, score, rationale, latency, token/cost
   estimates, `correlation_id = eval:<run_id>:<case_id>`).
5. Summary: `score = Σ(weight·pass) / Σ(weight)`, `error_rate = errors /
   total`; **verdict = PASS iff score ≥ threshold AND error_rate ≤
   max_error_rate**.
6. Audit: `run.started` / `run.finished` (with verdict, tokens, cost, by)
   in `audit.jsonl`, the bell and the bus.
7. After a restart, runs stuck in `running` are marked `failed
   (interrupted by kernel restart)` on plugin load — nothing hangs forever.

## Config snapshot & `config_changed`

Every run pins (Trial spec §3):

```json
{
  "provider_chain": ["gemini:gemini-2.5-flash", "groq:llama-3.3-70b"],
  "model": "gemini-2.5-flash",
  "prompt_hash": "sha256:...",       // of the enabled cases' input+judge
  "judge_model": "gemini-2.5-pro",
  "temperature": 0,
  "trail_version": "tarelgo-trail/1.0",
  "git_sha": "abc1234",
  "dry_run": false,
  "by": "cli", "note": "prompt v7"
}
```

`prompt_hash` covers the suite content — change one prompt and the hash
changes. When any of `provider_chain`, `model`, `prompt_hash`,
`judge_model`, `temperature` differ between two compared runs,
`eval_compare` returns **`config_changed: true`** and relabels every flip
as `config_changed` instead of `regression` — you changed the experiment,
so "worse" is not a regression, it is the new baseline question.

## compare: the flip table

```json
{
  "ok": true,
  "config_changed": false,
  "changed_fields": [],
  "runs": {"a": {"id": 41, "verdict": "PASS", "score": 0.94},
           "b": {"id": 42, "verdict": "FAIL", "score": 0.72}},
  "flips": {
    "pass_to_fail":  [{"case_id": 9, "judge": "contains", "delta": "regression"}],
    "fail_to_pass":  [{"case_id": 3, "judge": "llm_judge", "score": 0.85}],
    "went_to_error": [{"case_id": 7, "error": "case_timeout: ..."}]
  },
  "new_cases": [],
  "removed_cases": [],
  "latency_delta": {"mean_ms": 120, "p95_ms": 340},
  "cost_delta": {"rub": 1.4},
  "warnings": ["llm_judge noise: case 3 unstable in run b (3 judge runs, median applied) — rerun recommended"]
}
```

Deltas are `run_b − run_a`: positive latency/cost = run B is heavier.
`run_b` omitted → the suite's pinned baseline is used.

## Reports

`eval_report` writes two files into the plugin jail
(`data/plugins/eval-runner/reports/`) and returns their paths plus a
markdown preview:

```
# Eval: triage_tickets_v1 — run #42
config: gemini-2.5-flash @ sha256:bc67e0 (git abc1234), T=0, judge gemini-2.5-pro · live · by cli

verdict: **PASS** (score 0.94 vs threshold 0.9) · 17/18 pass · 0 fail · 1 error · cost ~4.20 RUB · p95 3.1s

| # | case | verdict | judge | score | Δ to baseline |
|---|------|---------|-------|-------|---------------|
| 3 | angry client escalation | PASS | llm_judge | 0.85 | ^ fail->pass |
| 9 | invoice with VAT | FAIL <br>_(expected 'ИТОГО: 100.00'...)_ | contains | 0.00 | v pass->fail |
```

The JSON payload carries the machine-readable twin for CI.

## The separate eval budget

Eval spend lands in its own bucket — the `eval_budget` table (one row per
day, tokens + estimated RUB) — **never** in the agents' daily limits or
connect quotas (those belong to production runs; the harness bypasses them
on purpose). Config: `budget_daily_tokens` (default 200 000) and
`budget_daily_cost_rub` (default 50 ₽), `0` = unlimited. When the bucket
is exhausted: `eval_run` refuses new runs, and a running run is
**cancelled between cases** — never a runaway, never a stolen coin.

Cost is *estimated* from `provider_prices_json` (₽ per 1M tokens, exact
model match then longest prefix; unknown models price 0 but still count
tokens). One honest note: the kernel exposes usage totals per LLM call, so
`tokens_in`/`tokens_out` are chars/4 estimates split from the real total.

## Security model

- **Injection gate (fail-closed).** Every case input and every `llm_judge`
  rubric passes the injection scan before anything reaches a model. When
  the bundled `prompt-injection-guard` plugin is loaded, its detectors,
  weights and threshold are reused verbatim; otherwise the plugin uses a
  local copy of the critical pattern families. A hit at/over the threshold
  → the case ends `ERROR injection_blocked` and the trail never executes.
- **side_effect fail-closed.** A `side_effect=1` case in a live (non-dry)
  run ends `ERROR requires_dry_run` — it is never executed.
- **Dry-run allowlist.** Dry-run mode (config `allow_dry_run=1` AND
  `eval_run` with `dry_run=true`) executes cases behind a strict action
  allowlist: `generate_text`, `store`, `notify_admin`. Any other action
  fails closed with `blocked by eval dry-run (side-effect guard)` before
  it can touch the world. There is no "intercept arbitrary actions" hook
  in Plugin API 2.1, so the allowlist seam (the interpreter accepts a
  caller-supplied action runner) is the fail-closed answer.
- **HITL pause refused.** A trail that pauses on `wait_approval` inside an
  eval case ends `ERROR paused_at_hitl` — an eval must never hang waiting
  for a human.
- **No secrets in the store.** Provider keys stay in the kernel's
  Fernet-encrypted settings; the eval DB holds cases, runs, results and
  the budget only.
- **Everything audited.** Run starts/finishes/cancels, refusals, case
  errors, baseline pins — `audit.jsonl` (rotated), the kernel event bell,
  and `custom.evalrunner.*` bus events (tarelgo-logs with `capture=all`
  records them; security-audit records the failure signals).

## Configuration (Plugins page)

| Key | Default | What it does |
|---|---|---|
| `default_threshold` | `0.9` | Suite default when `eval.create` passes no threshold |
| `max_error_rate` | `0.1` | ERROR share that forces FAIL regardless of score |
| `min_cases` | `3` | Minimum enabled cases a run accepts |
| `case_timeout_sec` | `60` | Wall-clock cap per case (hung trails are abandoned) |
| `temperature` | `0` | Recorded in the snapshot; enforced on llm_judge calls |
| `judge_model` | *(empty)* | llm_judge model; empty = first chain provider's model |
| `judge_retries` | `3` | Max judge attempts for borderline scores (median wins) |
| `allow_dry_run` | `0` | Master switch for dry-run runs (fail-closed default) |
| `auto_baseline` | `0` | `1` = PASS runs auto-pin the baseline (score not worse) |
| `budget_daily_tokens` | `200000` | Daily eval token cap (`0` = unlimited) |
| `budget_daily_cost_rub` | `50` | Daily eval cost cap in RUB (`0` = unlimited) |
| `provider_prices_json` | gemini-flash 10/30, groq 5/15 | `{model: {in, out}}` ₽ per 1M tokens |
| `db_path` | `evals.db` | SQLite file name inside the plugin jail |

Every field has a hover tooltip (`tip:`) on the Plugins page.

## CLI

```bash
python3 scripts/tarelgo eval list
python3 scripts/tarelgo eval cases triage_v1
python3 scripts/tarelgo eval create triage_v1 --name "Triage" --threshold 0.9
python3 scripts/tarelgo eval add-case triage_v1 --file cases.json
python3 scripts/tarelgo eval run triage_v1 --wait        # poll until done
python3 scripts/tarelgo eval run triage_v1 --dry-run     # needs allow_dry_run=1
python3 scripts/tarelgo eval status 42
python3 scripts/tarelgo eval compare 41 42
python3 scripts/tarelgo eval report 42 --json
python3 scripts/tarelgo eval baseline triage_v1 41
python3 scripts/tarelgo eval cancel 42
```

The CLI drives the SAME plugin the kernel loads (discover → enable → the
kernel action dispatcher); there is no second implementation. On the VPS
run it from the install dir (`/opt/tarelgo-aia` by default) as the service
user so the data dir permissions stay right:

```bash
cd /opt/tarelgo-aia && sudo -u aia python3 scripts/tarelgo eval list
```

## Permissions table

| Permission | Value | Why |
|---|---|---|
| `network` | *(none)* | The plugin makes no HTTP calls of its own; LLM traffic rides the kernel provider chain |
| `secrets` | *(none)* | Provider keys stay in the kernel settings |
| `fs` | true | Own SQLite store, audit journal and reports under `data/plugins/eval-runner/` |
| `approvals` / `tasks` / `pride` / `ingest` | false | The harness runs its own worker thread; it needs no HITL transport, task door, roster or ingest |

## Worked example: create → run → compare → see the regression

```bash
# 1. the suite
python3 scripts/tarelgo eval create triage_v1 --name "Triage" --threshold 0.9

# 2. golden cases (cases.json: array of {input, judge})
python3 scripts/tarelgo eval add-case triage_v1 --file cases.json

# 3. first run — becomes the baseline
python3 scripts/tarelgo eval run triage_v1 --wait
python3 scripts/tarelgo eval baseline triage_v1 1

# 4. change the prompt in cases.json (or switch the model in Settings)…

# 5. run again and compare
python3 scripts/tarelgo eval run triage_v1 --wait
python3 scripts/tarelgo eval compare 1 2
```

Output (abridged):

```json
{"config_changed": false,
 "flips": {"pass_to_fail": [{"case_id": 9, "judge": "contains",
                             "delta": "regression"}],
           "fail_to_pass": [{"case_id": 3, "judge": "llm_judge",
                             "score": 0.85}]},
 "latency_delta": {"mean_ms": -210, "p95_ms": -340},
 "cost_delta": {"rub": -0.8}}
```

Case 9 got **worse — red regression**. Case 3 got better. Spend went down.
That is the whole loop.

## Honest limitations (v1.0)

- `tokens_in` / `tokens_out` are estimates (chars/4 split of the real
  usage total); cost is priced from `provider_prices_json`. The kernel
  does not expose per-call in/out splits to plugins yet.
- The case trail rides the production provider path, so the TRAIL's
  per-call temperature is whatever the kernel chain uses; the snapshot
  records the configured value, and the plugin's own llm_judge calls
  always pin `temperature: 0`.
- `json_schema` validation is a subset (types / required / properties /
  items / enum), not a full JSON-Schema implementation.
- The injection gate reuses the guard's detectors when the guard plugin is
  loaded; with the guard disabled it falls back to a local copy of the
  critical families (both are heuristics, not verdicts).
- `git_sha` is best-effort (`git rev-parse` in the repo root; empty when
  the deploy is not a git checkout).

## Tests

`python3 tests/test_eval_runner.py` — 77 checks, ALL GREEN without any LLM
keys: manifest sanity, discovery/enable, suite lifecycle, async PASS run
with deterministic judges, audit + budget, baseline + MD/JSON reports,
fail-closed dry-run (side_effect refusal, allowlist blocking), injection
gate (input + rubric), compare (`config_changed` labeling vs true
regression), budget refusal + mid-run cancellation, llm_judge median /
pinning / failures, case-timeout abandonment, `eval.cancel` between cases.
