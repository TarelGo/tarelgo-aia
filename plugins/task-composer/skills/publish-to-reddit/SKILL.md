---
name: publish-to-reddit
description: A post to a subreddit, with its rules respected.
category: content
---

# publish-to-reddit

Publishes to a subreddit after checking the rules first: self-promo programs, flairs, limits — Reddit bans fast.

## When to call

A storefront in niche subreddits. Mandatory for the reddit part of the content plan.

## Trail flow (steps)

1. searxng_search — the subreddit rules (site:reddit.com <sub> rules).
2. generate_text — a post shaped to the rules + a flair.
3. wait_approval — a human checks it against the rules.
4. reddit_post — publish.

## HITL

wait_approval is mandatory: subreddits ban self-promo faster than your analytics can react.

## AIA wiring (real actions)

- reddit_post (reddit-publisher) + searxng_search
- generate_text + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
