---
name: request-signature
description: Request a signature via the local tarelgo-signer.
category: solana
---

# request-signature

Transaction signing by a local signer: tarelgo-signer lives next door (a loopback connect); private keys never leave it and never enter the tree.

## When to call

Any operation that needs a wallet signature: payout, transfer, mint — safe, the key never shows up.

## Trail flow (steps)

1. http_call (loopback connect to tarelgo-signer) — assemble the transaction.
2. wait_approval — the human sees WHAT is being signed.
3. http_call — the signing request; the signature comes back in the response.
4. store — the signature for the next step.
Secrets live in the signer; only identifiers enter the tree.

## HITL

wait_approval is mandatory: a signature = money. Without a verdict the signing request does not go out (fail-closed).

## AIA wiring (real actions)

- http_call (kernel, loopback tarelgo-signer, network=internal)
- wait_approval + store
- NO keys in the tree parameters (house rule #4)

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
