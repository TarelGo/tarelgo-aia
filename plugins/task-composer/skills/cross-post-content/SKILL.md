---
name: cross-post-content
description: One piece of content to several platforms, on a schedule.
category: content
---

# cross-post-content

One draft — several platforms: the format is adapted per platform and the timing is staggered, so there is no single volley.

## When to call

When the content is one but the channels are many: the release-day announcement.

## Trail flow (steps)

1. generate_text — the master draft.
2. wait_approval — one approval for the whole batch.
3. store — save the batch text.
4. An OR chain of posts: tg_post → x_post → reddit_post (one failure does not sink the batch).
5. Scheduling — different patrol windows on the AIKI bindings.

## HITL

One wait_approval per batch; each platform has its own limit in the publisher config.

## AIA wiring (real actions)

- store + the OR chain of posts: tg_post / x_post / reddit_post
- UTM tagging: utm-link-builder (no network)
- generate_text + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
