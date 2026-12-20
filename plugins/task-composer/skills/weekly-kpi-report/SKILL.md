---
name: weekly-kpi-report
description: A report on the week's metrics.
category: reports
---

# weekly-kpi-report

The weekly report: publishing activity, leads, failures, token spend — with the dynamics against last week and conclusions.

## When to call

The team's steady rhythm: the Friday report into the channel or the forum, without manual assembly.

## Trail flow (steps)

1. log_stats — the week's counters (take two windows and subtract).
2. log_digest — the events worth mentioning.
3. generate_text — the report: numbers, dynamics, 3 takeaways.
4. wait_approval → notify_send (channel) / discourse_post_topic (forum).

## HITL

Publishing the report goes through wait_approval; into DMs — straight away.

## AIA wiring (real actions)

- log_stats / log_digest (tarelgo-logs)
- generate_text + wait_approval + notify_send / discourse_post_topic

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
