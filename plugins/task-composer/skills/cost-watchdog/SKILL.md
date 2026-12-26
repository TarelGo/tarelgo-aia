---
name: cost-watchdog
description: Watch the agents' token and money spend.
category: reports
---

# cost-watchdog

Watches the budget: token spend per agent and per task, the approach to the daily limit — and stops the burners.

## When to call

Free tiers run out on the least convenient day; spend control is pride hygiene.

## Trail flow (steps)

1. log_search — tokens for the window, per agent.
2. generate_text — the top consumers and the anomalies.
3. notify_admin — the warning.
4. Threshold crossed — wait_approval "keep spending?"; REJECT/silence — the task is shut down (the kernel's fail-safe).

## HITL

Extending the budget goes only through wait_approval: silence stops the spend.

## AIA wiring (real actions)

- log_search / log_stats (tarelgo-logs) — tokens in the log
- resource-limiter (plugin) — budgets and the overflow policy
- generate_text + notify_admin + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
