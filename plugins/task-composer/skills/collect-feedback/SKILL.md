---
name: collect-feedback
description: Collect reviews after a closed deal.
category: leadgen
---

# collect-feedback

After the deal, asks for a review: finds the deal, drafts one short personal question, collects the answers and places them on the platforms (with HITL).

## When to call

Social proof after the deal closes; carry the good impression into a review.

## Trail flow (steps)

1. http_call — the list of closed deals for the period.
2. generate_text — the personal question (one, short).
3. wait_approval.
4. notify_send — the question goes to the client.
5. The client's answer → generate_text — a draft review for the platform → wait_approval → http_call.

## HITL

Both the question and the review publication go through wait_approval; the review is published only with the client's consent.

## AIA wiring (real actions)

- http_call (deals/platforms) + store
- generate_text + wait_approval + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
