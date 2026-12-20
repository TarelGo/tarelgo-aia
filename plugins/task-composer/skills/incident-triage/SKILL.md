---
name: incident-triage
description: Take the alert, read the logs, propose a fix.
category: devops
---

# incident-triage

The first responder: takes the alert, gathers the telemetry (network, CI, logs), forms a hypothesis of the cause and prepares a plan — the decision stays with the human.

## When to call

A night alert, a morning review: the hypothesis is ready before you open the laptop.

## Trail flow (steps)

1. The alert — the Trail's trigger (the event custom.tarelgo.github.webhook.* or anomaly-alert).
2. net_probe / net_dns_check / llm_ping — is the infrastructure alive.
3. gh_status — is it CI.
4. log_search — the trace in the logs.
5. generate_text — the hypothesis + the plan of action.
6. notify_admin + wait_approval — a human applies the decision.

## HITL

Remediation (rerun, rollback, deploy) goes only through wait_approval; triage is read-only.

## AIA wiring (real actions)

- net_probe / net_dns_check / llm_ping / net_report (net-doctor)
- gh_status (github-bridge) + log_search (tarelgo-logs)
- generate_text + notify_admin + wait_approval

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
