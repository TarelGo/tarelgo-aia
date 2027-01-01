# resource-limiter

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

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

## Honest limits

- Cost is approximated by tokens — no per-model USD price table yet.
- A kernel restart loses per-run counters (runs are short-lived); the
  daily budget persists.

## Usage

Enable the plugin on the **Plugins** page, grant the secrets,
then call its actions from a run (action surface declared in
`plugin.yaml`):

```text
The free, default-on resource governor of TarelGo AIA (OWASP LLM10, Unbounded Consumption). Per-run budgets: LLM calls, tool calls and tokens (estimated before each call, reconciled with the real usag
```
