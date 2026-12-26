---
name: fetch-rss-digest
description: Collect new RSS items and build a digest — the core of the Patrol.
category: top10
---

# fetch-rss-digest

Polls the subscriptions, reads the items that appeared since the last poll and folds them into a readable digest with headlines and links.

## When to call

The Patrol's morning run: what happened in the sources overnight. The core of the Patrol and the foundation of daily-digest.

## Trail flow (steps)

1. rss_poll — items new since the last cursor.
2. generate_text — the digest: top-5, one line per item, links.
3. notify_send — to the owner (or discourse_post_topic — into the forum, via wait_approval).

## HITL

Reading needs no HITL; posting the digest into the forum goes only through wait_approval.

## AIA wiring (real actions)

- rss_poll / rss_tail (rss-reader) — the cursor is stored by the plugin
- generate_text — the folding (kernel)
- notify_send — delivery (notify-hub)
- discourse_post_topic — posting into the forum (kernel, after HITL)

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
