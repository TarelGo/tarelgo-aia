---
name: code-review-pr
description: Review a PR with comments (via the GitHub API).
category: devops
---

# code-review-pr

Reviews a pull request: reads the diff, finds the problems, leaves line comments and a verdict — merging only through HITL.

## When to call

The team's review queue; AIKI as the first reviewer, the human as the final one.

## Trail flow (steps)

1. gh_pr op=files — the PR diff.
2. gh_read — file context around the changes.
3. generate_text — the findings: bugs, style, tests, security.
4. gh_pr op=comment — inline comments.
5. wait_approval → gh_pr op=merge (hitl=true — the merge gate).

## HITL

Merging goes only through wait_approval (hitl on gh_pr op=merge). The comments are posted as the bot, signed tarelgo-review.

## AIA wiring (real actions)

- gh_pr / gh_read / gh_commits (github-bridge — the official TarelGo Development plugin pack)
- generate_text + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
