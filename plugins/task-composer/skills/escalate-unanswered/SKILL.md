---
name: escalate-unanswered
description: Find unanswered questions and notify the alpha.
category: forums
---

# escalate-unanswered

Finds questions hanging without an answer longer than the threshold and escalates them to the alpha — as a list, with a link and a draft reply.

## When to call

The forum's SLA: a question unanswered for 24–48 hours escalates to a human, not to silence.

## Trail flow (steps)

1. discourse_latest + discourse_search — threads without replies.
2. cond has_new_replies — filters out the quiet ones.
3. generate_text — the list: question, author, age, draft reply.
4. notify_admin + notify_send — escalation to the alpha.
5. The reply — a separate run, through wait_approval.

## HITL

The notification needs no HITL (it invites a human, it is not an agent action); the reply always goes through wait_approval.

## AIA wiring (real actions)

- discourse_latest / discourse_search (discourse-bridge)
- has_new_replies (kernel condition)
- generate_text + notify_admin + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
