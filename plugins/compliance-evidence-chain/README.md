# compliance-evidence-chain — the tamper-evident twin journal

**Version:** 1.1.1 · **License:** MIT · **Author:** TarelGo

security-audit answers *what happened*. The next question is harder:
**PROVE nothing was edited afterwards.** This plugin keeps an append-only,
hash-chained JSONL journal where every tool call and every LLM call lands:

```json
{"ts": 1766..., "seq": 418, "kind": "tool.call", "data": {"action": "notify_send"},
 "owasp": "LLM05", "prev_hash": "9f2a…", "hash": "1cbe…"}

hash = SHA-256(prev_hash + SHA-256(canonical body))
```

Any later edit or deletion breaks the chain, and `evidence_verify` names
the exact seq where it broke. The plugin observes and always allows —
fail-open by nature: evidence must never delay or block real traffic.

## Rotation: by size, archived, never deleted by default

- The active journal rotates **by size**: threshold = the `max_mb` config,
  which follows the `TARELGO_AUDIT_MAX_MB` env var when left empty
  (default **100 MB**).
- The outgrown file moves into the fs-jailed `archive/` directory as
  `evidence-<date>-<time>.jsonl` and a fresh active file starts.
- **The chain continues across the rotation**: the first line of the
  fresh file is an explicit `audit.rotation` marker whose `prev_hash` is
  the hash of the last line of the archived file — nothing is silently
  cut, and `evidence_verify` walks archives first (name-sorted, oldest
  first) to prove it.
- **Archives are never deleted by default.** `keep_rotations` > 0 is a
  deliberate admin cap (oldest archived files beyond it are deleted);
  0 — the default — keeps everything. The disk-budget answer for the
  whole audit wave is the OS-level logrotate config for the kernel's own
  audit log (see `deploy/logrotate-tarelgo-aia.conf` in the main repo),
  not silent plugin-side pruning.

Every rotation is announced on the event bus (`custom.audit.rotated`,
recorded by security-audit).

## Actions

| Action | Params | Result |
|---|---|---|
| `evidence_verify` | — | re-walk the WHOLE chain (archives first) -> `{evidence.verdict}` intact/BROKEN, `{evidence.lines}`, `{evidence.archives}`, `{evidence.head}`, `{evidence.broken_at}` |
| `evidence_bundle` | `lines?` (≤10000) | export the last N lines + chain head as an offline-verifiable JSON bundle -> `{evidence_bundle.file}` |
| `evidence_size` | — | journal + archive footprint as one compact text -> `{evidence_size.total_mb}` — built for the weekly audit patrol |

## The weekly audit patrol (recipe)

Schedule this tree once a week on the Tasks page — it reports the journal
footprint and the chain verdict to Telegram:

```json
{"op": "THEN", "items": [
  {"act": "evidence_verify", "params": {}},
  {"act": "evidence_size", "params": {}},
  {"act": "notify_send", "params": {"channel": "main",
          "title": "Weekly audit patrol",
          "text": "{evidence_size.text}\n{evidence.verdict} ({evidence.lines} lines, {evidence.archives} archive(s))"}}
]}
```

If the chain ever reports BROKEN — treat it as an incident: nobody edits
these files in normal operation.

## Offline verification for an auditor

`evidence_bundle` produces a JSON file an auditor can verify without this
kernel: recompute `SHA-256(prev_hash + SHA-256(canonical(body without
hash)))` per line and check `prev_hash` chaining. The bundle's `head` is
the chain head to compare against a value shared earlier (e.g. from a
previous `evidence_verify`).

## OWASP Agentic Top 10 labels

Each entry may carry a coarse, **self-assessed** slot label (LLM01
injection traffic, LLM02 output handling, LLM05 improper tool use, LLM07
prompt leakage, LLM06 HITL approvals) — a navigation aid over the
journal, not a certification claim. Turn it off with `owasp_map: 0`.

## Permissions (as declared in plugin.yaml)

| Permission | Why |
|---|---|
| `fs: true` | journal + `archive/` + bundles in the fs-jailed data dir |
| hooks: all four decision hooks | records every tool / LLM call, always answers allow |
| events: `custom.audit.rotated` | rotation announcements for the security-audit journal |
| network: none | zero network, zero ports, zero new dependencies |

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)
