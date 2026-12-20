---
name: post-to-discourse
description: Create a Discourse topic or reply — the base skill for anyone with a forum.
category: top10
---

# post-to-discourse

Prepares a post or a reply for Discourse: reads the thread for context, writes a draft, runs it through the text guard and sends it to a human for approval before publishing.

## When to call

A support thread, an announcement, an answer to a forum question — anywhere the forum is the storefront. The core of forum-swarm quads.

## Trail flow (steps)

1. discourse_search — has it been answered already (duplicates).
2. discourse_read_topic with last_posts=N — a transcript of who said what.
3. generate_text — the draft, in the forum's voice.
4. text_guard — stop words, caps, links.
5. wait_approval — a human reads the draft.
6. discourse_post_topic (new topic) or discourse_post_reply (reply).

## HITL

wait_approval is mandatory: publishing without a verdict is forbidden by the composer's house rule. Silence until the TTL expires = REJECT; nothing goes out.

## AIA wiring (real actions)

- discourse_search / discourse_topic (discourse-bridge) — search and reading
- discourse_read_topic — a transcript of the last N posts (kernel)
- discourse_post_topic / discourse_post_reply — publishing (kernel; idempotency, max_per_day, pride_cooldown already built in)
- text_guard (text-guard) — local filter
- wait_approval — HITL

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
