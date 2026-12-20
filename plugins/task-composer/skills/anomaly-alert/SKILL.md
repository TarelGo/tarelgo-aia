---
name: anomaly-alert
description: Notify about strange behavior (a sharp rise in errors).
category: reports
---

# anomaly-alert

A strangeness detector: a sharp rise in errors, a burst of activity, atypical agent behavior — with a notification and a hypothesis of the cause.

## When to call

Notice the problem before it becomes an incident; the pride's night shift.

## Trail flow (steps)

1. log_health + log_search — errors in the window against the norm.
2. behavioral-anomaly-detector — behavior drift (its findings are read by events).
3. generate_text — the hypothesis of the cause + what to check.
4. notify_admin + notify_send — the alert with the details.
5. Next — incident-triage, with its own HITL.

## HITL

The alert needs no HITL; intervention (restarts, stops) goes through incident-triage and wait_approval, or the /stop levers from chat.

## AIA wiring (real actions)

- log_health / log_search (tarelgo-logs)
- behavioral-anomaly-detector (plugin) — fingerprint drift
- generate_text + notify_admin + notify_send

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
