---
name: monitor-brand-mentions
description: Brand mentions across the web and social networks.
category: monitoring
---

# monitor-brand-mentions

Listens to the configured feeds and keywords, reads the new mentions and sends a digest with sentiment and links.

## When to call

Reputation: who is saying what about the brand, while it can still be answered.

## Trail flow (steps)

1. mentions_check — new mentions by keyword.
2. hashtag_check — Mastodon/Bluesky trends around the brand.
3. generate_text — the digest: where, what, sentiment, whether a reply is worth it.
4. notify_send — to the owner; the reply goes through reply-to-comments with HITL.

## HITL

Monitoring needs no HITL; any public reply goes only through wait_approval.

## AIA wiring (real actions)

- mentions_check (brand-mention-listener) + hashtag_check (hashtag-tracker)
- generate_text + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
