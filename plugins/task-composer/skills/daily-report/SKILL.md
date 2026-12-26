---
name: daily-report
description: Collect the day's metrics and events and send a report to Telegram/email.
category: top10
---

# daily-report

The day in one message to a human: what the agents did, what broke, where a verdict is being waited for.

## When to call

Evening run: understand what the pride is doing without opening the panel. For everyone who wants to understand their agents.

## Trail flow (steps)

1. log_stats — counters for the day; log_digest — a ready log digest.
2. rss_tail + mentions_check — the day's context (what's out there).
3. generate_text — the report: numbers, anomalies, what needs a decision.
4. notify_send — the telegram channel; email — via the email-link announce.

## HITL

The report is reading: no HITL. Its recommendations are executed by separate Trails, each with its own approvals.

## AIA wiring (real actions)

- log_stats / log_digest (tarelgo-logs)
- rss_tail (rss-reader) + mentions_check (brand-mention-listener)
- generate_text + notify_send; email-link announce_to — the mail copy

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
