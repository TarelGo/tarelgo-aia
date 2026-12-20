---
name: track-competitor-prices
description: Changes in competitors' prices and terms.
category: monitoring
---

# track-competitor-prices

Watches the competitors' pricing pages: a price change, a plan appearing or vanishing — with a summary and a notification.

## When to call

Price intelligence for positioning; react to a competitor's discount the same day.

## Trail flow (steps)

1. page_check — the pricing pages (the list is in the config).
2. store — the previous values for comparison.
3. On change — generate_text: who, what, by how much, what to do.
4. notify_send — a notification with the details.

## HITL

Reading needs no HITL. The reaction (your prices, your posts) runs as separate Trails with their own verdicts.

## AIA wiring (real actions)

- page_check / page_tail (page-watch) + store
- generate_text + notify_send; XOR — one competitor per run, so the quota is not burned

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
