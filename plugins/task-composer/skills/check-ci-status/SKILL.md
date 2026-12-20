---
name: check-ci-status
description: Track the CI status and notify.
category: devops
---

# check-ci-status

Watches CI: the commit's status, failed jobs, logs — and notifies with a verdict and a next step.

## When to call

After every push and before every merge; the release branch's night watch.

## Trail flow (steps)

1. gh_status — the ref's combined status.
2. gh_actions op=runs / op=run / op=jobs — the details of the failure.
3. On failure — generate_text: a hypothesis + gh_read of the log.
4. notify_admin / notify_send — a card with the verdict.

## HITL

Watching needs no HITL; rerun/cancel goes only through wait_approval.

## AIA wiring (real actions)

- gh_status / gh_actions (github-bridge)
- generate_text + notify_admin + notify_send + wait_approval (for rerun/cancel)

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
