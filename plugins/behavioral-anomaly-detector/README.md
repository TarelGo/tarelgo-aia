# behavioral-anomaly-detector — the drift sensor

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Learns how every agent **actually behaves** — which tools it runs, in what
order, which hosts `http_call` touches, how wide a run bursts — and flags the
deviations: an unfamiliar tool, an unseen transition, a brand-new host, a
burst. Pure observation over real outcomes: no LLM, no network, nothing to
talk around. It strengthens `tool-call-policy-enforcer` and feeds
`security-audit` with structured findings.

![behavioral-anomaly-detector — plugin card in the admin panel](../../docs/screenshots/plugins/behavioral-anomaly-detector.png)

First days are **learning**: the profile fills from live traffic and
anomalies start firing once it has substance (`min_events`). Because the
profile keeps refreshing, legitimate drift quietly becomes the new normal.

| Action | What it does |
|---|---|
| `anomaly_profile` | Current per-agent fingerprint: tools, bigrams, hosts, bursts, learning status |
| `anomaly_reset` | Wipe a profile and start learning over (after a deliberate role change) |

## How it watches

- `before_tool_call` hook — every tool call is compared against the agent's
  profile: unfamiliar tool, unseen transition (tool A → tool B never seen),
  unseen host, burst (more than `burst_cap` calls in one run).
- Findings are marked in `meta.security.anomaly`, emitted as
  `custom.anomaly.detected` and visible to `security-audit`.

## Permissions

| Permission | Value |
|---|---|
| `network` / `secrets` / `ingest` | none |
| `fs` | yes — bounded, rotated profile JSONL in the plugin jail |
| hooks | `before_tool_call`, `on_failure: fail-open` |

## Config (Plugins page)

- **learn_days** — days of pure learning before anomalies fire (default `3`,
  `0` = never fire, pure profiler).
- **min_seen** — occurrences needed for a tool to count as familiar (default `3`).
- **min_events** — profile events before sequence checks start (default `30`).
- **burst_cap** — tool calls in one run before a burst flag (default `40`).

Ships **default on** (Wave S3 security set). Observe-only by design: it
never blocks anything — it makes drift visible.

## Usage

Enable the plugin on the **Plugins** page, grant the secrets,
then call its actions from a run (action surface declared in
`plugin.yaml`):

```text
anomaly_profile — The behavioral profile for one agent (or all): tools, transitions, hosts, events -> facts.anomaly_profile.
anomaly_reset — Wipe the stored behavioral profile (fresh learning window) -> facts.anomaly_reset.
```
