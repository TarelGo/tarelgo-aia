# tool-call-policy-enforcer — deterministic policy on every tool call

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Enforces declarative policy on **every tool call before execution** — no
second LLM, nothing to talk around. Rules per action (and a global `*`
fallback): allowed request hosts, allowed methods, path prefixes, forbidden
command strings, per-param caps. It knows how to **clean** as well as block:
ghost params the LLM invented beyond the action's schema are stripped
(enforce mode), oversized strings are truncated.

![tool-call-policy-enforcer — plugin card in the admin panel](../../docs/screenshots/plugins/tool-call-policy-enforcer.png)

| Action | What it does |
|---|---|
| `enforcer_report` | Decisions of the window: blocked, cleaned, marked — per action and rule |

## How it enforces

- `before_tool_call` hook, priority 90 — deterministic matchers:
  `in` / `not_in` / `host_in` (wildcards `*.example.com`) / `prefix` /
  `prefix_deny` / `regex_deny` / `max_len`.
- **observe** (default): reports, marks `meta.security.enforcer`, emits
  findings — touches nothing, full compatibility.
- **enforce**: blocks rule violations and cleans params (strips ghost
  params, truncates strings above `builtin_max_len`).
- Fail-closed: a crashed enforcer blocks the call, never waves it through.
  Every decision is emitted for `security-audit`.

## Permissions

| Permission | Value |
|---|---|
| `network` / `secrets` / `fs` / `ingest` | none |
| hooks | `before_tool_call`, `on_failure: fail-closed` |

## Config (Plugins page)

- **mode** — `observe` (default) or `enforce`.
- **policy_json** — the declarative policy, JSON:
  `{"actions": {"http_call": {"params": {"url": {"host_in": ["api.example.com"]},
  "method": {"in": ["GET","POST"]}}}, "*": {"strings_deny": ["rm -rf ",
  "DROP TABLE"]}}, "strip_unknown": true, "builtin_max_len": 4000}`.
- **builtin_max_len** — truncate string params above N chars in enforce mode
  (default `4000`, `0` = off).

Ships **default on** with an empty policy (zero defaults, full
compatibility). Write the policy, watch the report, then flip to `enforce`.

## Example

Call `enforcer_report` from a Trail node (the action description: Summarize the last enforcer decisions (in-memory window): blocked / cleaned / flagged counts by action -> facts.enforcer_report).
Accepts a params object — every accepted key is listed in the manifest
and on the Plugins page:

```json
{"act": "enforcer_report", "params": {}}
```

The action answers in the pack-wide contract shape
`(ok: bool, detail: str)` — a refusal is a data response, never a
crash. See `plugin.yaml` for all 1 action(s) and
`CHANGELOG.md` for the version history.
