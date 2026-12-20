---
name: route-lead-to-crm
description: Push a lead into AmoCRM/Bitrix24/Google Sheets.
category: leadgen
---

# route-lead-to-crm

Stores the lead in the CRM over the API: creating the deal/row, source tags, no duplicates — keyed by the external lead_id.

## When to call

The bridge between hunting and the funnel: the lead does not get lost in the chat, it lives in the CRM.

## Trail flow (steps)

1. The lead is already in the variables (store from find-hot-leads).
2. http_call — search for a duplicate by lead_id.
3. http_call — create the deal/row (AmoCRM/Bitrix24/Sheets — whitelist connects).
4. store — the crm_id for the next steps.

## HITL

Creating a CRM record needs no HITL (an internal system); text to the client goes only through a verdict.

## AIA wiring (real actions)

- http_call (kernel) — the CRM endpoints through configured connects
- store — lead_id / crm_id between steps

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
