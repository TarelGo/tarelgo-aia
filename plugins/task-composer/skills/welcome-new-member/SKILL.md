---
name: welcome-new-member
description: A greeting for the newcomer, with useful links.
category: forums
---

# welcome-new-member

Welcomes the newcomer: finds their first activity, drafts a greeting with links to the rules and starter topics, keeps the tone friendly.

## When to call

The forum's first impression; cuts the first-week churn of newcomers.

## Trail flow (steps)

1. discourse_latest — fresh first posts from newcomers.
2. generate_text — the greeting: their name, links to the rules/guide, without being pushy.
3. text_guard.
4. wait_approval.
5. discourse_post_reply — into their thread (where they will see it).

## HITL

wait_approval: the greeting is the face of the forum; tone matters more than speed.

## AIA wiring (real actions)

- discourse_latest (discourse-bridge)
- generate_text + text_guard + wait_approval + discourse_post_reply

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
