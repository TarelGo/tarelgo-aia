---
name: find-hot-leads
description: Hunt for hot requests on forums and in comments.
category: leadgen
---

# find-hot-leads

Intent hunting: fresh "looking for / need / recommend" requests on forums, in comments and in feeds — with urgency scoring.

## When to call

Freelancers and agencies: leads who posted in a forum yesterday, not a dead list from a database.

## Trail flow (steps)

1. discourse_search + mentions_check — requests by keyword.
2. searxng_search — wider (external platforms).
3. generate_text — scoring: intent, urgency, budget, fit with the offer.
4. notify_send — the top lead(s) of the day + store (the lead_id for the CRM).

## HITL

Contact with a lead goes only through draft-outreach-message and wait_approval; the search needs no HITL.

## AIA wiring (real actions)

- discourse_search / discourse_leads (discourse-lead-tracker) + mentions_check + searxng_search
- generate_text + store + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
