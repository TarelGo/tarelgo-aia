---
name: watch-page-changes
description: Track changes on a page (price, terms, announcement) and notify.
category: top10
---

# watch-page-changes

Watches a page: SHA-256 over the normalized text; on change — a notification with a summary of what changed.

## When to call

Universal monitoring: a competitor's price, plan terms, an announcement, a documentation page, a service status.

## Trail flow (steps)

1. page_check — the current text + the page hash.
2. store — keep the hash (compared against the previous run).
3. On change — generate_text: a human summary of the differences.
4. notify_send — "the page changed: ...".

## HITL

Pure reading: HITL is not needed. The notification is just a message.

## AIA wiring (real actions)

- page_check / page_tail (page-watch)
- store — the hash between runs (kernel)
- generate_text + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
