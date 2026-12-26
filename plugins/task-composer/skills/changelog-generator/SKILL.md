---
name: changelog-generator
description: Assemble a changelog from commits/PRs.
category: devops
---

# changelog-generator

A changelog from history: merges and commits since the last release, grouped and written in human language.

## When to call

A Friday release without an evening dig through history; CHANGELOG.md always current.

## Trail flow (steps)

1. gh_pull / gh_commits — the history since the last tag.
2. gh_pr op=list (state=closed, merged) — what landed.
3. generate_text — the groups: Added/Fixed/Changed, no noise.
4. gh_write (hitl=true) — CHANGELOG.md, the new version's section.

## HITL

gh_write is hitl=true: the changelog reaches main only through a verdict.

## AIA wiring (real actions)

- gh_pull / gh_commits / gh_pr op=list / gh_write (github-bridge)
- generate_text + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
