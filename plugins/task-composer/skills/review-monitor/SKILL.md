---
name: review-monitor
description: Reviews: Yandex Maps, 2GIS, Trustpilot, G2.
category: monitoring
---

# review-monitor

Collects new reviews from the platforms, scores the sentiment and drafts the owner's replies — especially to the negative ones.

## When to call

Local business and SaaS: the speed of the reply to negativity decides the rating.

## Trail flow (steps)

1. page_check / http_call — the review pages (platforms without an open API are read as pages).
2. generate_text — sentiment and priority (negative first).
3. notify_send — the review digest.
4. The reply draft — generate_text + wait_approval; publishing — http_call to the platform (or by hand).

## HITL

A reply in the brand's name goes only through wait_approval. Platforms watch auto-replies closely.

## AIA wiring (real actions)

- page_check / http_call (kernel + page-watch)
- generate_text + notify_send + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
