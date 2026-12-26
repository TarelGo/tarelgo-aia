---
name: bounty-apply
description: Find a bounty (Superteam Earn/GitHub) and prepare an application.
category: solana
---

# bounty-apply

A bounty hunter: finds the fitting bounties, matches them against the skills, prepares the application and the repository — sending goes through HITL.

## When to call

Monetizing the pride: the Solana ecosystem pays for tasks; an application filed on time is half the success.

## Trail flow (steps)

1. searxng_search — open bounties (Superteam Earn and others).
2. gh_search op=issues label:bounty — bounties on GitHub.
3. generate_text — the matching: the bounty against our skill set, the deadline.
4. notify_send — the list of candidates to the human.
5. wait_approval — the choice of bounty.
6. gh_issue op=create — the application (or gh_pr — the solution into a fork).

## HITL

The application and any solution go only through wait_approval; the list of candidates is just a notification.

## AIA wiring (real actions)

- searxng_search + gh_search / gh_issue / gh_pr (github-bridge)
- generate_text + notify_send + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
