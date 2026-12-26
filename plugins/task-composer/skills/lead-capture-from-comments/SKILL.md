---
name: lead-capture-from-comments
description: Find people with intent in the comments and build a lead list.
category: top10
---

# lead-capture-from-comments

Listens to comments and mentions, catches the phrasing of intent ("looking for...", "need...", "any advice...") and builds a lead list with context and a draft reply.

## When to call

Freelancers and small business: leads from comments and forums while they are hot. Lead generation without cold calls.

## Trail flow (steps)

1. mentions_check — mentions by keyword.
2. discourse_topic — the discussion context around each one.
3. generate_text — scoring: intent, urgency, draft reply.
4. notify_send — the lead list to the owner; store — the lead_id.
5. http_call — (optional) puts it into the CRM.

## HITL

Replying to a lead goes only through wait_approval: personal messages on autopilot are the road to a ban.

## AIA wiring (real actions)

- mentions_check (brand-mention-listener) + discourse_topic (discourse-bridge)
- generate_text + store + notify_send
- http_call — pushing into the CRM over a whitelist connect (kernel)

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
