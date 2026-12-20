# GitHub Issue Triage

**Issues Atom feed -> NEURO triage report (P0/P1/P2 + verdict) -> HITL verdict -> Telegram.**
The maintainer opens the phone, reads ten triage lines, presses Approve — the report lands in the chat. The repo itself is never touched by the machine.

## Install (one command)

```bash
python3 scripts/template-install.py github-issue-triage \
    --url http://127.0.0.1:8000/<your-hidden-admin-path> \
    --passphrase '<panel-passphrase>'
```

## Setup (3 minutes)

1. Enable **text-guard**, **telegram-approval**, **notify-hub**. Create a **Connect** named `github` (protocol `https`, host `github.com`, port `443`, network `public`; no API key needed — the issues feed is public).
2. Edit the imported task: put YOUR repo into the `visit_read` URL (`https://github.com/<owner>/<repo>/issues.atom`).
3. Bind the `Triage open issues` task in **Patrol** (e.g. weekdays 09:00, 1 run/day).
4. Every workday morning: a triage card on your phone. Approve -> the report goes to the maintainer chat.

## Files

| File | What it is |
|---|---|
| `template.yaml` | the panel-importable agent (`Issue Triage`, breed NEURO) |
| `trail.json` | the bare tree |

## Why the Atom feed (honest note)

The issue listing travels to NEURO through the kernel's `{read_text}` variable (captured by `visit_read`) — that is the read path the kernel freezes as trusted API 2.x today. `github-bridge` actions return their output into the run journal but do not expose template variables, so the feed is the clean, supported pipe. With `github-bridge` enabled you can extend the trail with `gh_label` / `gh_issue_comment` after the HITL verdict — the human decision stays the gate.

## Honest notes

- The public feed carries the latest issues (not the full backlog). For deep backlog sweeps use `github-bridge`'s `gh_issue` (op=list) in a manual run and read the journal.
- Triage lines are ADVISORY. Auto-labeling the repo without a human verdict is a one-line change — and a bad idea for a public repo.
