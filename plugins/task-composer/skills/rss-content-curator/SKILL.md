---
name: rss-content-curator
description: A news digest by keyword.
category: monitoring
---

# rss-content-curator

A feed curator: RSS items are filtered by keyword, sorted by significance and turned into a digest, ready to publish into the forum or a channel.

## When to call

A niche publication on autopilot: digests for the forum's readers without hand-reviewing the feeds.

## Trail flow (steps)

1. rss_poll — new items.
2. generate_text — the keyword filter + the trimming + the digest structure.
3. wait_approval — a human sees the final shape.
4. discourse_post_topic — publishing the digest (or notify_send — the internal variant).

## HITL

wait_approval before discourse_post_topic: the digest is a public artifact of the forum.

## AIA wiring (real actions)

- rss_poll / rss_tail (rss-reader)
- generate_text + wait_approval + discourse_post_topic / notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
