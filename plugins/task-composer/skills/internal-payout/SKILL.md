---
name: internal-payout
description: A transfer between the pride's agents (with HITL).
category: solana
---

# internal-payout

An internal transfer: a bounty to an agent or a settlement between the pride's agent "wallets" — assemble, sign, send, track.

## When to call

Settlements inside the team: a bounty for a task, a partner's share — with a human at every step.

## Trail flow (steps)

1. http_call — assemble the transfer transaction.
2. wait_approval — the amount, the recipient, the fee (the first verdict).
3. request-signature — signing via tarelgo-signer (the second verdict).
4. http_call — send to the network.
5. watch-incoming-payment — the recipient's confirmation.

## HITL

TWO wait_approvals: the transfer and the signature. Silence on either one — REJECT; the transaction is not reassembled on its own.

## AIA wiring (real actions)

- http_call + wait_approval + store
- request-signature (tarelgo-signer) + watch-incoming-payment

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
