---
name: triage-inbox
description: Read the inbox (email/forum/chat), sort out what matters and propose replies.
category: top10
---

# triage-inbox

Gathers the inbox from every channel, sorts it by importance and drafts replies to the hot items. Saves an hour a day.

## When to call

Morning: mail, direct messages, mentions — one run, with priorities and drafts.

## Trail flow (steps)

1. email_tail — fresh mail; discourse_latest — forum activity.
2. wa_chat_read / max_chat_read / wx_chat_read — messenger inboxes.
3. generate_text — sorting: now / later / spam + draft replies.
4. notify_send — a digest of "what's waiting for you".
5. Replies — each one through wait_approval before sending.

## HITL

A reply draft is never sent without wait_approval. Spam goes quietly into the report, unanswered.

## AIA wiring (real actions)

- email_tail (email-link) / discourse_latest (discourse-bridge)
- wa_chat_read (whatsapp-adapter) / max_chat_read (max-adapter) / wx_chat_read (wechat-adapter)
- generate_text + notify_send + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
