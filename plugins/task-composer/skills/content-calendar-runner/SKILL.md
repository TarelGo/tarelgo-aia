---
name: content-calendar-runner
description: Run publications by the calendar.
category: content
---

# content-calendar-runner

A publication calendar on the Patrol's bindings: every post gets its own window and frequency, XOR mode holds "one slot per day".

## When to call

A steady content flow without the manual "remind me to post".

## Trail flow (steps)

1. The AIKI binding: window, runs/day, weekdays — that is the calendar.
2. ran_already_today — protection against a double run.
3. generate_text, then text_guard, then wait_approval.
4. The XOR operator — one post from the topic pool per run (a human approves one, not five).

## HITL

Every post goes through wait_approval; the calendar publishes nothing without verdicts.

## AIA wiring (real actions)

- the Patrol's bindings (Connects → Bindings) + ran_already_today
- XOR (kernel tree op) — picking one topic
- generate_text + text_guard + wait_approval + publisher plugins

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
