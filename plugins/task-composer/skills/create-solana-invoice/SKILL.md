---
name: create-solana-invoice
description: Issue a Solana Pay link/QR.
category: solana
---

# create-solana-invoice

A bill in Solana Pay: a link with the recipient, the amount and the reference — plus a notification to the client with the QR.

## When to call

Accepting payment in USDC/SOL without a processor; an invoice to a lead from the funnel.

## Trail flow (steps)

1. http_call — assembling the pay string solana:<recipient>?amount=...&reference=<uuid>.
2. store — the reference (that is how we look up the payment).
3. wait_approval — the amount and the recipient right in front of a human.
4. notify_send — the link/QR to the client.

## HITL

wait_approval is mandatory: an invoice is money. A human checks the amount and the address.

## AIA wiring (real actions)

- http_call (kernel, loopback/whitelist connect) — assembling the pay string
- store (reference) + wait_approval + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
