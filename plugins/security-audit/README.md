# security-audit

**Version:** 1.3.2 · **License:** MIT · **Author:** TarelGo

The free, **default-on** flight recorder of TarelGo AIA (Plugin API 2.0,
Wave S2). It decides nothing and blocks nothing — it records.



## What it does

Subscribes to the kernel event bus and appends one JSON line per event to
`data/plugins/security-audit/audit.jsonl`:

```json
{"ts": "2026-12-14T12:00:00", "seq": 42, "event": "tool.call.blocked",
 "data": {"by": "prompt-injection-guard", "hook": "before_tool_call",
          "action": "send_email", "reason": "score 4.1 [exfiltration]"}}
```

## Config (Plugins page)

| Key | Default | Meaning |
|---|---|---|
| `scope` | `security` | `security` — blocked/failed calls, approvals, plugin failures, `custom.*` security findings. `all` — additionally every started/finished call and agent message. Apply with a reload. |
| `max_mb` | *(empty)* | rotate `audit.jsonl` into the `archive/` directory past this size. Leave empty to follow `TARELGO_AUDIT_MAX_MB` (default **100 MB**) |
| `keep_rotations` | `0` | `0` = rotated journals are ARCHIVED and **never deleted** (the disk budget belongs to the OS logrotate config — see `deploy/logrotate-tarelgo-aia.conf` in the main repo). A positive number is a deliberate cap: the oldest archives beyond it are deleted |

## What lands in the `security` scope

- `llm.call.blocked` / `tool.call.blocked` — with the blocker plugin and reason
- `llm.call.failed` / `tool.call.failed`
- `approval.requested` / `approval.granted` / `approval.denied` — the full HITL trail
- `plugin.failed`
- `custom.security.injection` (prompt-injection-guard), `custom.dlp.finding`
  (dlp-redaction), `custom.limiter.exceeded` (resource-limiter)
- the fail-closed wave (v1.3.1-security1): `custom.email.verdict_rejected_no_code`
  / `_bad_code` / `custom.email.auth_fail` (email-link),
  `custom.webhook.rejected_no_secret` / `_bad_hmac` / `custom.webhook.hmac_optional`
  (webhook-hub), `custom.telegram.refused` / `custom.discord.refused`
  (transports), `custom.audit.rotated` (evidence chain), `custom.disk.low`
  (net-doctor) — every refusal of the wave is on the record here
- the log-deck wave (v1.2.1): `custom.logs.pruned` — every APPLIED log
  cleanup (tarelgo-logs `log_gc`, null1-core `null1_gc`) lands here as
  the audit trail of what was pruned, by which source, how much

## Honest limits

- Plain JSONL — tamper-evident hash-chained evidence is the future
  `compliance-evidence-chain` (Wave S4), not this plugin.
- `seq` restarts per process; timestamps and rotation names keep order.
- Records what the bus emits; silent internal verdicts are out of reach.

Zero network, zero new dependencies, zero ports, fail-closed by manifest
(though it holds no decision hooks — it is pure observation).

## v1.3 — the sandbox / budgets / federation waves (kernel 1.3.3)

Three new event families land in the journal:

- `custom.sandbox.spawned` / `.exceeded` / `.killed` / `.refused` — the
  plugin subprocess sandbox: every spawn (pid, budgets), every kill
  (timeout / CPU / OOM) and every fail-closed refusal
  (`AIA_PLUGIN_SANDBOX=0` with `sandbox: true` in the manifest);
- `custom.null1.limit_exceeded` / `custom.null1.budget_reset` — the
  per-NULL1 budget alerts and period clears;
- `federation.stale` / `federation.unavailable` / `federation.revoked` —
  the hub client's graceful-degradation transitions and revocation
  signals.
