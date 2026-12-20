---
name: write-tests
description: Propose tests for the changed code.
category: devops
---

# write-tests

A test generator: reads the changed code and writes test cases for the changes, on a separate branch, via a HITL push.

## When to call

Coverage without the grind; before a refactor and after it.

## Trail flow (steps)

1. gh_commits op=compare — what changed.
2. gh_read — the changed files and their neighbors.
3. generate_text — tests against the code's contracts.
4. gh_branch op=create + gh_push (hitl=true) — the tests/<slug> branch.
5. gh_pr op=create — a PR with the tests, up for review.

## HITL

gh_push is always hitl=true: code enters the repository only after a verdict.

## AIA wiring (real actions)

- gh_commits op=compare + gh_read + gh_branch + gh_push + gh_pr (github-bridge)
- generate_text + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
