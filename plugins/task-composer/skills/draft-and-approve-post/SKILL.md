---
name: draft-and-approve-post
description: Draft a post and send it for confirmation before publishing.
category: top10
---

# draft-and-approve-post

The "propose, don't publish" pattern: the draft passes the guards and lands on approval; when the human approves, the saved text goes out — not a regenerated one.

## When to call

Protection against spam and bans: any post to a social network or a site. A wrapper over any publisher plugin.

## Trail flow (steps)

1. generate_text — the draft ({text} continues down the chain).
2. text_guard — the filter.
3. wait_approval — a human reads it.
4. Approve — the publisher plugin posts the same draft (tg_post / x_post / reddit_post / post).
5. Reject — nothing goes out, zero external calls.

## HITL

wait_approval is the center of the pattern: only the saved draft; regeneration after the verdict is forbidden.

## AIA wiring (real actions)

- generate_text + text_guard + wait_approval (kernel + text-guard)
- tg_post (telegram-publisher) / x_post (x-publisher) / reddit_post (reddit-publisher) / post (kernel, for configured connects)

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
