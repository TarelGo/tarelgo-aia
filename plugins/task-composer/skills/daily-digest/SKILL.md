---
name: daily-digest
description: The morning digest of events and tasks.
category: reports
---

# daily-digest

The pride's morning brief: what happened overnight (web, feeds, forum), what waits for a verdict, what broke — before the first cup of coffee.

## When to call

Starting the day with context: one message instead of ten tabs.

## Trail flow (steps)

1. rss_tail + mentions_check — the outside world overnight.
2. discourse_latest — forum activity.
3. log_tail — the pride's events (failures, quarantine).
4. generate_text — the digest: blocks, priorities, "your decisions".
5. notify_send — the binding's morning window.

## HITL

The digest needs no HITL; everything that needs a decision is flagged and waits for its Trails.

## AIA wiring (real actions)

- rss_tail + mentions_check + discourse_latest + log_tail
- generate_text + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
