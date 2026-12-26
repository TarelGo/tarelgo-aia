---
name: web-research-summary
description: Find sources on a topic, summarize them and return a brief with links.
category: top10
---

# web-research-summary

A search run on the topic: gather the sources, read the top ones, fold them into a brief with links and caveats about trust.

## When to call

Students, analysts, marketers: prep for a post, a competitor teardown, a quick dive into a topic.

## Trail flow (steps)

1. searxng_search — sources on the topic.
2. visit_read — read the top 3..5 results.
3. generate_text — the brief: key points, links, what contradicts.
4. notify_send to the owner, or discourse_post_topic (via wait_approval).

## HITL

Publishing the brief goes only through wait_approval. Internal notes go straight out.

## AIA wiring (real actions)

- searxng_search (searxng-search)
- visit_read (kernel)
- generate_text + store + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
