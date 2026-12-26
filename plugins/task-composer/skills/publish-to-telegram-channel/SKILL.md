---
name: publish-to-telegram-channel
description: A post to a Telegram channel, with Markdown and media.
category: content
---

# publish-to-telegram-channel

A formatted post into the channel: Markdown markup, preview off, a silent send at night.

## When to call

The channel's content plan: announcements, digests, cross-posts. One of the targets of cross-post-content.

## Trail flow (steps)

1. generate_text — the draft in Markdown (parse_mode=Markdown).
2. text_guard — cleanliness.
3. wait_approval — a human reads it.
4. tg_post — the send (silent=true at night, disable_preview to taste).

## HITL

wait_approval before tg_post is mandatory: the channel is a storefront, mistakes there are expensive.

## AIA wiring (real actions)

- tg_post (telegram-publisher): parse_mode, disable_preview, silent
- generate_text + text_guard + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
