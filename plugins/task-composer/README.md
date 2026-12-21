# task-composer

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The **prompt-plugin**: complex tasks from a fuzzy goal. Plugins do one
deterministic thing each; a *complex* task is a PLAN over many actions —
and a plan needs both a thinker and a verifier. This plugin is the pair:

- **the prompt half** — `compose_guide` emits the versioned house
  prompt (the *composer contract*): the tree schema, the operator
  semantics, the HITL-before-side-effects rule, draft-first, no inline
  secrets. The LLM reads it with the goal and drafts the plan as ONE
  JSON action tree. The prompt is data inside the plugin — versioned,
  tested, changeable only by a plugin release, like every skill
  contract.
- **the code half** — `compose_validate` parses the draft (markdown
  fences and surrounding prose tolerated) and checks it against the
  FROZEN kernel tree contract (executor ops THEN/AND/OR/XOR, guard ops
  IF/NOT/NOR/NAND over conditions only, the eight kernel conditions,
  depth and step caps, `wait_approval` required before side effects).
  `compose_submit` resolves the target agent from the pride roster and
  hands the tree to `ctx.tasks_submit` — a REAL kernel task with every
  kernel guard in force (full validator, daily submission caps, the
  kill switch, HITL pauses inside the tree).

The LLM proposes; the plugin disposes. A hallucinated action name, a
guard with executors inside, a side effect without a human gate — every
one of them dies in validation, not in production.

## The intended chat loop

```json
{"op": "THEN", "items": [
  {"act": "compose_guide", "params": {}},
  {"act": "generate_text", "params": {"prompt":
      "{composer_prompt}\n\nGOAL: {{text}}"}},
  {"act": "compose_validate", "params": {}},
  {"act": "wait_approval", "params": {"prompt": "Submit this plan?\n{composer_tree_json}", "via": "telegram", "timeout_hours": 24}},
  {"act": "compose_submit", "params": {"name": "composed from chat"}}
]}
```

Walkthrough: `compose_guide` puts the composer prompt into
`{composer_prompt}`; `generate_text` drafts the plan (the goal is the
run's `{text}`); `compose_validate` reads the draft from
`{llm_output}`; the human sees the exact tree in the approval;
`compose_submit` resubmits nothing — it reads the validated
`{composer_tree}` and asks the kernel to run it. An approval silence
REJECTS; a rejected plan never becomes a task.

Save the loop as a run template ("Compose a task") and complex-task
creation becomes a one-click habit.

## Actions

| Action | Params | Result |
|---|---|---|
| `compose_guide` | `goal` (optional — embedded into the prompt) | prompt into `{composer_prompt}`, version + caps into facts |
| `compose_validate` | `plan` (optional; default `{llm_output}`) | validated tree into `{composer_tree}` / `{composer_tree_json}`; facts `composer_steps`, `composer_depth`, `composer_hitl`, `composer_side_effects`, `composer_acts` |
| `compose_submit` | `plan` (optional), `agent` (name or id), `name`, `goal` | kernel task detail into `{composer_task}`; facts `composer_agent`, `composer_task_name`; one JSONL line in the plan journal |

## Permissions

| Permission | Value | Why |
|---|---|---|
| tasks | true | `ctx.tasks_submit` — the composed plan becomes a REAL kernel task |
| pride | true | agent resolution by name from the roster |
| fs | true | the plan journal `plans.jsonl` inside the data-dir jail |
| network | — | the composer never leaves the VPS |
| secrets | — | a tree must never carry secrets, so the composer never touches them |

## Config

| Key | Default | Meaning |
|---|---|---|
| `default_agent` | empty | agent NAME receiving composed tasks; empty = first ACTIVE `aia`-breed agent (then aiki, then neuro, then any active) |
| `max_steps` | `12` | executor actions per plan (1..30) — keeps a draft inside the kernel's `AIA_TREE_MAX_ACTIONS` fuse |
| `max_depth` | `3` | operator nesting (1..5); keep it <= the kernel's `AIA_TREE_MAX_DEPTH` or the kernel refuses the submitted tree |
| `require_hitl` | `true` | `true` = refuse side-effect plans without `wait_approval`; `warn` = accept and flag; `off` = accept silently (not recommended) |

## What counts as a side effect

Substring match on the action name: `_post`, `_comment`, `_send`,
`_publish`, `publish`, `_grant`, `_revoke`, `_issue`, `_create`,
`_delete`, `_wipe`, `_mint`, `_submit`, `_resolve`, `_restore`,
`_import`. Reading, drafting, listing, searching — no gate needed.

## Security posture

- The kernel stays the sole authority: the plugin's validation is a
  courtesy filter, the kernel re-validates every submitted tree with
  the real validator (unknown actions, depth fuses, disabled plugins).
- The plan journal records WHEN, WHO, HOW MANY STEPS and the ACTION
  NAMES — never the parameters (no secrets, no drafts on disk).
- Stdlib only; no background threads; no open ports; ships disabled.

## Notes for Pro sellers

The composer is the chat-side sales desk: "sell smtp-mailer to
buyer@example.com" in NEURO drafts the whole flow —
`wait_approval` -> `access_grant` -> `email_send` — as one reviewed
plan. See `PRO_KIT_RU.md` section 7.1 in the private kit for the
ready-made template.
