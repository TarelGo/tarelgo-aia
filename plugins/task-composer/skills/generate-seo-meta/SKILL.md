---
name: generate-seo-meta
description: Title, description and og tags for a post.
category: content
---

# generate-seo-meta

Meta fields for publishing: title up to 60, description up to 160, og tags in one JSON answer, ready for substitution.

## When to call

Every post before publishing: SEO packaging without third-party services.

## Trail flow (steps)

1. generate_text — strict JSON: {title, description, og_title, og_description}.
2. store — the fields into variables.
3. Substitution into the publisher parameters (the {facts.*} templates).

## HITL

Not needed: this is preparation, not publishing. The data lands in the human's card before the verdict.

## AIA wiring (real actions)

- generate_text (a strict JSON contract) + store
- the fields substitute into tg_post / x_post / post / http_call

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
