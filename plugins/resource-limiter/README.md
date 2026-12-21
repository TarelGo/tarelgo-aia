# resource-limiter

**Version:** 1.1.1 · **License:** MIT · **Author:** TarelGo

The free, **default-on** resource governor of TarelGo AIA (Plugin API 2.0,
Wave S2). Closes OWASP LLM10 — Unbounded Consumption: the kernel's
depth/action fuses bound the TREE, this plugin bounds the SPEND.

## Accounting

- Per-run counters keyed `source:run_id`: LLM calls, tool calls, tokens.
- Tokens are estimated before each call (chars/4 over prompt + system +
  untrusted) and **reconciled** from the real usage the kernel emits on
  `llm.call.finished` — no double counting. Blocked/failed calls keep
  their estimate: a limiter may over-count, never under-count.
- Optional global **daily token budget** in the kernel kv store
  (`limiter:daily:<date>`): survives restarts, covers ALL runs together
  — the token-flood / model-extraction guard.

## Enforcement

| Hook | flag mode (default) | block mode |
|---|---|---|
| `before_llm_call` | mark `meta.security.limiter` + emit event (an LLM call cannot pause) | refuse |
| `before_tool_call` | **HALT** — the run pauses, a human sees "approve to continue"; an approval lifts the caps by `grace_tool_calls` | refuse |

After `max_continuations` (default 2) approved continuations the next
overflow is blocked even in flag mode — budgets must bite eventually.

`wait_approval` actions are free (a human gate is the point). The
kernel's internal security traffic (`meta["_internal"]`) bypasses hooks
and is never counted.

## Config (Plugins page)

| Key | Default | Meaning |
|---|---|---|
| `mode` | `flag` | flag — pause for a human; block — refuse outright |
| `max_llm_calls_per_run` | `60` | 0 disables |
| `max_tool_calls_per_run` | `300` | 0 disables |
| `max_tokens_per_run` | `200000` | 0 disables |
| `daily_token_budget` | `0` | 0 = off; global, all runs, per calendar day |
| `grace_tool_calls` | `50` | cap lift per human approval |
| `max_continuations` | `2` | approvals per run before hard block |

## Event

`custom.limiter.exceeded` — `{limit, value, cap, action_taken, run_id,
agent_id, source}`; consumed by `security-audit`.

## Per-NULL1 hard budgets (v1.1)

null1-core 1.1 aggregates usage per sigil and maintains the atomic
snapshot file `data/plugins/null1-core/budget_snapshot.json`. This plugin
reads it in `before_llm_call` / `before_tool_call` and BLOCKS the next
call of an entity whose hard budget is exhausted — reason
`denied_by_null1_budget` — fail-closed regardless of the `mode` below and
the continuation grace: the admin's budget bites at the kernel. The
human gate (`wait_approval`) stays reachable even under a hard deny.
Every denial is audited (`custom.limiter.exceeded`, limit
`null1_<name>`); the soft alerts and the deny bookkeeping belong to
null1-core — this plugin is the enforcement arm only.

## Honest limits

- Per-run cost is approximated by tokens; per-entity cost lives in
  null1-core (provider prices, `cost_per_month`).
- A kernel restart loses per-run counters (runs are short-lived); the
  daily budget and the null1 snapshot persist.

## Example

`resource-limiter` has no tree actions: it registers kernel decision-point hooks
(before_llm_call, before_tool_call), and the kernel invokes it
automatically on every matching call — no Trail node needed. Watch its
verdicts on the Plugins page and in the `security-audit` journal:

```json
{"event": "custom.guard.verdict", "plugin": "resource-limiter"}
```

Enable the plugin on the Plugins page; every config key has a hover
tooltip there. See `plugin.yaml` for the full manifest.
