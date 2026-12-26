---
name: summarize-thread
description: A short summary of a long discussion.
category: forums
---

# summarize-thread

Folds a long thread into a summary: positions, decisions, open questions. Respects conversation memory — it answers what is at the end, not the first post.

## When to call

Returning to a 200-post thread; a weekly category summary; a digest for the team.

## Trail flow (steps)

1. discourse_read_topic with last_posts=N — a transcript of the last N posts (conversation memory).
2. generate_text — the summary: who argued what, what is decided, what is open.
3. notify_send / discourse_post_topic (via wait_approval).
4. discourse_digest — a ready folded digest of the category, if wider coverage is needed.

## HITL

A summary into DMs — no HITL; posting the summary into the thread — wait_approval.

## AIA wiring (real actions)

- discourse_read_topic (last_posts — kernel) + discourse_digest (discourse-bridge)
- generate_text + notify_send + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
