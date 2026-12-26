---
name: follow-up-sequence
description: A follow-up message sequence (with HITL).
category: leadgen
---

# follow-up-sequence

Walks the lead through the follow-up chain: the stage lives in variables, one message per period, every text held on approval, stop on reply.

## When to call

Deals die in silence; a chain of 2–3 touches saves the conversion without being pushy.

## Trail flow (steps)

1. store — the chain stage (0..N) keyed by lead_id.
2. cond ran_already_today — no more than once a day.
3. The reply check: wa_chat_read / email_tail — did they answer? stop the chain.
4. generate_text — the next step, softer every time.
5. wait_approval → notify_send / http_call — the send.

## HITL

EVERY message in the chain goes through wait_approval. A reply from the lead stops the chain automatically.

## AIA wiring (real actions)

- store + ran_already_today (kernel)
- wa_chat_read / email_tail — the reply check
- generate_text + wait_approval + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
