---
name: reply-to-comments
description: Draft replies to comments, with HITL.
category: content
---

# reply-to-comments

Reads the new comments, drafts personal replies and holds them on approval — publishing only after the verdict.

## When to call

Activity in the comments without auto-spam; audience management on your own.

## Trail flow (steps)

1. Comments: x_comment incoming mentions / reddit / telegram discussion / discord threads.
2. generate_text — a draft for each one (context + tone).
3. text_guard — cleanliness.
4. wait_approval — the batch of drafts.
5. Approve — x_comment / reddit_comment / tg_comment / discord_comment.

## HITL

wait_approval as a batch: the human flips through the drafts on one screen, not one by one.

## AIA wiring (real actions)

- generate_text + text_guard + wait_approval
- x_comment (x-commenter) / reddit_comment (reddit-commenter) / tg_comment (telegram-comments) / discord_comment (discord-comments)

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
