---
name: plan-task-with-template-composer
description: Turn a task in words into a Trail — the composer's meta skill.
category: meta
---

# plan-task-with-template-composer

The bridge between words and execution: takes a goal in human language, assembles a plan with the help of the skill catalog and walks it through validation and approval into a real kernel task.

## When to call

Every new recurring job of the pride starts here: describe the goal — get a validated Trail, waiting on approval.

## Trail flow (steps)

1. compose_skills — the catalog of available skills, in {composer_skills}.
2. compose_guide (goal=..., skill=<name>) — the composer's prompt contract (+ the skill template, if one is given).
3. generate_text — the plan as ONE JSON tree.
4. compose_validate — the check against the kernel's frozen contract (HITL before side effects is mandatory).
5. wait_approval — a human reads the plan.
6. compose_submit — the plan becomes a REAL kernel task (the execute-on-approve gate for dangerous plans).
7. compose_status — what happened to the task.

## HITL

wait_approval is the center of the skill: the LLM proposes, the human decides. Dangerous plans get an extra gate from the composer itself (submit_gate=auto).

## AIA wiring (real actions)

- compose_skills / compose_guide / compose_validate / compose_submit / compose_status (task-composer v3 — this plugin)
- generate_text + wait_approval (kernel)
- Your own skill template: <name>/SKILL.md in data/plugins/task-composer/skills/ (fs jail), data wins over bundled

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
