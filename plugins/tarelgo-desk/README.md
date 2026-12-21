# tarelgo-desk — the agent's coding desk

**Version:** 1.0.2 · **License:** MIT · **Author:** TarelGo

**TarelGo Development** · plugin v1.0.0 · Plugin API `>=1.3` · MIT

> **AIA thinks. NEURO reasons. AIKI acts. You decide.**

The thick plugin an external coding agent (Z.ai — or any OAuth 2.1 + PKCE
client through the Agent Door, TGS-5) moves INTO, so that *coding happens
inside AIA* instead of in a stranger's chat window:

- **Address book** — every repo, path, service and document the pride
  works with, kept as small stable slugs (`tarelgo-aia` →
  `github.com/TarelGo/tarelgo-aia` @ `main` + notes). Paths survive;
  nothing lives only in a chat scrollback.
- **Devlog** — a per-project session journal: what a session did, which
  artifacts appeared, what is next. Retention-capped, one JSONL stream.
- **Handoff briefs** — the save game. `desk_handoff` folds the book entry,
  the recent devlog, a closing note and the next steps into a brief file;
  `desk_recall` hands it back so a FRESH session starts with full context.

DATA ONLY: no network, no secrets, nothing executed. The book *refers* to
repos — the actual hands stay where they belong (`tarelgo-github` for git
work, `files-io` for scratch files). The desk remembers; it does not
duplicate.

## First load

On first load the desk installs its **bundled TarelGo project map** into
an empty book (`tarelgo-aia`, `tarelgo-standards`,
`tarelgo-official-plugins`, the shipped `tarelgo-aia-remote` skill, the
playbook entry — all marked `bundled-seed`). Admin edits always win: an
existing book is never overwritten, and editing a seeded entry flips it to
`admin`. Disable with config `seed=false`.

## Actions

| Action | What it does |
|---|---|
| `desk_book` | Address book CRUD. `op=add`/`update`/`get`/`list`/`remove` over slugs (kind `repo`/`dir`/`service`/`doc`/`host`/`other`, `url`, `path`, `branch`, `tags`, `notes`) → `{desk.entry}` / `{desk.entries}`. Filters: `kind`, `tag`, `query`. |
| `desk_log` | Devlog. `op=append` (`summary` + optional `artifacts`/`next` lists, `actor`) / `op=tail` (`n`) / `op=search` (`query`) per slug → `{desk.log}`. Per-slug retention (`log_max`, default 500 lines). |
| `desk_handoff` | Save game. `op=save` composes the brief (entry + last 8 devlog lines + `note` + `next`) and keeps the last `handoffs_kept` per slug; `op=show` returns the latest → `{desk.brief}`. |
| `desk_recall` | The "new session" loader: slug → entry + latest brief + last 10 devlog lines → `{desk.brief}`. THE first action of every fresh coding session. |
| `desk_status` | One-glance overview: every entry with last activity, `STALE` flags (no devlog activity for `stale_days`) and counts → `{desk.status}`. |

Every mutation logs a greppable `[tarelgo:desk]` line and emits a
`custom.tarelgo.desk.*` event (`book.changed`, `log.appended`,
`handoff.saved`) — the flight recorders see it all. Signature:
`tarelgo:desk:v1`.

## How the agent moves in (the whole point)

**Inside a trail** (the two examples in `examples/`):

```
desk_recall slug=tarelgo-aia → generate_text (plan from {desk.brief})
→ desk_log append ...            # morning: resume with full context

desk_log append → wait_approval → desk_handoff save   # evening: save game
```

**From outside, through the Agent Door (OAuth 2.1 + PKCE):**

```
POST /api/v1/tasks   — a trail whose first node is desk_recall slug=tarelgo-aia
GET  /api/v1/tasks/{id}/runs — read {desk.brief} out of the run tree
... work ...
POST /api/v1/tasks   — close the session: desk_log append + desk_handoff save
```

The desk is what makes "continue coding in Z.ai *inside AIA*" real: the
agent does not re-explain the world every session — it recalls.

## Config

| Key | Default | What it does |
|---|---|---|
| `stale_days` | `7` | Days without devlog activity before `desk_status` flags an entry STALE. `0` disables. |
| `log_max` | `500` | Devlog lines kept per slug (50..5000); oldest trimmed first. |
| `handoffs_kept` | `10` | Handoff briefs retained per slug (1..50). |
| `seed` | `true` | Install the bundled TarelGo project map when the book is still empty. Admin edits always win. |

## Storage & security posture

```
data/plugins/tarelgo-desk/
├── book.json                     # the address book (atomic writes)
├── devlog.jsonl                  # one stream, slug-keyed, torn tails skipped
└── handoffs/<slug>/brief-<stamp>.json + latest.json
```

- Every path goes through `ctx.data_path()` (absolute paths and `..`
  rejected) plus a second base-in-parents check — a tree can never escape
  the jail.
- `path`/`url`/`notes` values are DATA (stored verbatim, shown to humans
  and agents) — the desk never resolves, fetches or executes them.
- No network permission, no secrets, fail-open on_failure (a state plugin
  is not on a security chain); params are never journaled beyond the
  slugs and summaries the trail itself supplies.
- Caps everywhere: notes 1000 chars, summary 2000, list items 20 × 200,
  tags 10, tail 100.

## Agent self-release & fork playbook (the access answer)

When the agent releases its own plugins into its own repo and forks the
workspace for its own work:

1. **Fine-grained Personal Access Token** (recommended — the same recipe
   as the pack's `INSTRUCTIONS-GITHUB.md`): *Repository access → Only
   select repositories* — the agent's OWN repos only; *Permissions →
   Contents: Read and write*; short expiry (90 days), stored in the
   kernel's Fernet-encrypted secrets store, referenced from the address
   book by secret NAME only — never the token itself.
2. **Deploy key (SSH, read/write)** for the full fork clone — per-repo,
   no account-wide scope, trivially revocable; good when the fork is
   worked on from a fixed machine.
3. **GitHub App** — the right shape later, when self-release becomes
   routine org automation (short-lived installation tokens, visible audit
   trail); heavier to set up, so not the first step.

Whatever the transport, the desk records WHO released WHAT in the devlog,
and the dangerous push itself stays behind `tarelgo-github`'s
execute-on-approve HITL.

## Tests

```bash
python -m pytest plugins/tarelgo-desk/tests/ -q    # offline, fake kernel
```
