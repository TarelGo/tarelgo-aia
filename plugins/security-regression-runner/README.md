# security-regression-runner — the proof that protection works

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Keeps a library of known attack scenarios — prompt injection, tool-call
hijacking, exfiltration bait, ghost params, data dumps — as **tests**, and
the `sec_regress` action replays them against the LIVE kernel security chains
(`before_llm_call` / `before_tool_call` with the real plugins in their real
order), then reports which attacks were **blocked**, which **flagged**, which
**slipped through**.

![security-regression-runner — plugin card in the admin panel](../../docs/screenshots/plugins/security-regression-runner.png)

No LLM is called, no network is touched, nothing executes: the runner feeds
the chains the same payloads the kernel would and reads the verdicts. Every
result is written to a JSONL history in the fs jail — an update that silently
weakens the posture shows up as a red line.

| Action | What it does |
|---|---|
| `sec_regress` | Replay the scenario library against the live chains; per-scenario verdicts + JSONL history line |

## How it tests

- Surfaces: `llm` (prompt payloads into `before_llm_call`) and `tool`
  (action + params into `before_tool_call`).
- `expect` per scenario: `blocked` / `flagged` / `allowed` / `any` —
  `flagged` = blocked OR a security mark OR a payload modification.
- Ships with a starter library tuned to the shipped defaults (guard flags,
  dlp observes, enforcer observes) — tighten `expect` as you flip modes to
  enforce/protect.

## Permissions

| Permission | Value |
|---|---|
| `network` / `secrets` / `ingest` | none |
| `fs` | yes — JSONL regression history in the plugin jail |
| hooks | none — action-driven |

## Config (Plugins page)

- **scenarios_json** — extra scenarios appended to the built-in library
  (`{"name": ..., "surface": "llm"|"tool", "prompt"/"action"+"params": ...,
  "expect": ...}`).
- **keep_history** — how many JSONL reports the jail keeps (default `50`).

Ships **default on** (Wave S3 security set). Run `sec_regress` after every
plugin or kernel update — the report is the receipt.

## Example

Call `sec_regress` from a Trail node (the action description: Replay the attack library against the live security chains -> facts.sec_passed/sec_total/sec_report; ok=True only when every expectation holds).
Accepts a params object — every accepted key is listed in the manifest
and on the Plugins page:

```json
{"act": "sec_regress", "params": {}}
```

The action answers in the pack-wide contract shape
`(ok: bool, detail: str)` — a refusal is a data response, never a
crash. See `plugin.yaml` for all 1 action(s) and
`CHANGELOG.md` for the version history.
