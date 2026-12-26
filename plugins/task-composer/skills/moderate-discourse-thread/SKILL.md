---
name: moderate-discourse-thread
description: Check a thread for toxicity/spam and propose an action.
category: forums
---

# moderate-discourse-thread

Thread screening: toxicity, spam, offtopic — with a verdict and a recommended action (hide/close/flag); the decision stays with the human.

## When to call

A morning walk of the forum after the overnight spike; protects the forum without a round-the-clock moderator.

## Trail flow (steps)

1. discourse_topic — the thread with its posts.
2. text_guard — on every post (stop words, caps, links).
3. generate_text — the verdict: toxicity / spam / ok + a recommendation.
4. notify_send — a card with the recommendation to the alpha.
5. wait_approval — a human applies the action with one verdict.
6. http_call — the Discourse moderation API (hide/close/flag).

## HITL

Moderation actions (hide, close, ban) go only through wait_approval; the recommendation — yes, the execution — no.

## AIA wiring (real actions)

- discourse_topic (discourse-bridge) + text_guard
- http_call — the Discourse moderation endpoints (kernel, whitelist connect)
- generate_text + notify_send + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
