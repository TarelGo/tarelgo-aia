---
name: watch-incoming-payment
description: Track an incoming transaction by reference.
category: solana
---

# watch-incoming-payment

Payment patrol: looks for the transaction with our reference in the mempool/ledger, confirms it and notifies on arrival.

## When to call

After create-solana-invoice: close the deal as soon as the payment arrives.

## Trail flow (steps)

1. http_call — RPC: getSignaturesForAddress / search by reference.
2. Not found — ran_already_today holds the interval, the Trail repeats.
3. Found — generate_text: confirmed, amount, sender.
4. notify_send — "paid"; store — the payment_id for the CRM.

## HITL

Watching needs no HITL; what to do with the payment (access, delivery) — the next Trails, with their own verdicts.

## AIA wiring (real actions)

- http_call (RPC endpoints over a whitelist connect)
- store + ran_already_today + generate_text + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
