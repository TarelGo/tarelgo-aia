---
name: draft-outreach-message
description: A personal message to a lead (a draft).
category: leadgen
---

# draft-outreach-message

Builds a personal message to a lead from the lead's own words: no template blast, with context and one clear ask.

## When to call

The first contact with a lead from find-hot-leads or route-lead-to-crm; the reply rate beats templates by an order of magnitude.

## Trail flow (steps)

1. The lead's context: {read_text} or store from previous runs.
2. generate_text — the draft: a nod to their words, the offer, one question.
3. text_guard — the tone.
4. wait_approval — a human edits and confirms.
5. notify_send (email via the email-link) or http_call — the send.

## HITL

wait_approval is mandatory: a personal message in your name is reputation.

## AIA wiring (real actions)

- generate_text + text_guard + wait_approval
- notify_send (email-link announce) / http_call — delivery

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
