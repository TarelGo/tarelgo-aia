---
name: answer-forum-question
description: Draft an answer to a question from the knowledge base.
category: forums
---

# answer-forum-question

Answers forum questions from the knowledge base: looks for duplicates, builds the answer from its own sources, cites honestly and holds the forum's tone.

## When to call

Unanswered questions are the top source of churn. Day-to-day work for forum-swarm quads.

## Trail flow (steps)

1. discourse_search — has it been answered already.
2. The knowledge base: searxng_search (external) + mcp-bridge (your own MCP sources).
3. generate_text — the answer with sources, admitting what is unknown.
4. text_guard + wait_approval.
5. discourse_post_reply.

## HITL

wait_approval is mandatory: a reply posted in the forum's name is reputation. Silence = REJECT; the question goes to the next run.

## AIA wiring (real actions)

- discourse_search + discourse_read_topic (discourse-bridge)
- searxng_search / mcp-bridge — the sources
- generate_text + text_guard + wait_approval + discourse_post_reply

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
