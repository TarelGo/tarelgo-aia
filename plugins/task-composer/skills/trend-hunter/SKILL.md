---
name: trend-hunter
description: Trends on a topic (Google/Twitter/Telegram).
category: monitoring
---

# trend-hunter

Catches trends on the topic: search spikes, hashtags, discussions — and returns a list with a read on where you can still make it in time.

## When to call

Content and product: write about what people are searching for right now.

## Trail flow (steps)

1. searxng_search — search spikes on the topic.
2. hashtag_check — Mastodon/Bluesky hashtags.
3. rss_poll — fresh news on the topic.
4. generate_text — the top-5 trends: what, why, the window of opportunity.
5. notify_send — the digest; a post on the trend goes through draft-and-approve-post.

## HITL

The digest needs no HITL; publishing goes through wait_approval in the matching skill.

## AIA wiring (real actions)

- searxng_search + hashtag_check + rss_poll
- generate_text + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
