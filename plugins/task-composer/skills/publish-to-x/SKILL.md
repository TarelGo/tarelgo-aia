---
name: publish-to-x
description: A post/thread on X — with the paid-API flag.
category: content
---

# publish-to-x

Publishes a post or a thread on X. IMPORTANT: the X API is a paid tier (Basic+), so every run always flags the cost and goes through HITL.

## When to call

A presence on X without manual work; teardown threads. Check that the token and the tier are paid for before wiring the connect.

## Trail flow (steps)

1. generate_text — a draft of at most 280 characters (or a thread).
2. text_guard + a length counter.
3. wait_approval — the card says it explicitly: paid API.
4. x_post — publish.

## HITL

wait_approval is mandatory: every send to X costs money. Silence = REJECT = budget saved.

## AIA wiring (real actions)

- x_post (x-publisher) — X API v2, paid tier
- generate_text + text_guard + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
