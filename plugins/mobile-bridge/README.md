# mobile-bridge — the schema-driven UI bridge for TarelGo Mobile

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

**Official TarelGo Development plugin (free pack).**

TarelGo Mobile (the native Flutter app) must not ship a wall of 70+
hard-coded buttons: service plugins have no place on a phone, new plugins
appear every release, and a hard-coded UI means an app-store update for
every pack change. The fix is **schema-driven UI**: the phone renders what
the instance actually offers, from a catalogue this plugin owns.

What you get:

| Piece | What it does |
|---|---|
| `catalog.json` | The curated UI catalogue — groups (Approvals, Diagnostics, Memory, Trails, Logs), 22 user-facing actions with form schemas, titles and tooltips. The phone renders buttons and forms from this file, so a new plugin lands on the phone **without an app update**. |
| `mobile_catalog` | Action: catalogue health check — version, groups, mobile-visible action ids, counts. Also the ready-made payload for the kernel's future External Agent Door. |
| `mobile_hitl_queue` | Action: pending HITL approvals as phone cards (who asks, what, for how long). |
| `mobile_summary` | Action: one-call home-screen snapshot — the pride roster (agents), pending approvals count and cards, catalogue version. |
| `/ingest/mobile-bridge` | The command door (kernel's token-gated endpoint + a second factor): `ping`, `hitl_resolve` (Approve/Reject from the phone), `run_action` (launch a catalogue-allowlisted action as a REAL kernel task). |

Ships **disabled**. Stdlib only, no network of its own, fail-closed.

---

## Quick start

1. Copy `plugins/mobile-bridge/` into your `plugins/` directory.
2. **Rescan** on the Plugins page, then **Enable**.
3. Set the two security knobs on the Plugins page:
   - secret `mobile_device_token` — a long random string (this activates
     the command door; until it is set the door refuses everything);
   - config `mobile_default_agent_id` — the agent id that `run_action`
     runs catalogue actions as.
4. Point the phone at the instance:
   - catalogue: fetch `catalog.json` from this pack repo (public) — the
     app caches it and re-fetches on version change;
   - data & commands: the kernel's `/api/v1` OAuth surface for the queue,
     runs and verdicts, and the command door for one-tap verdicts.

## The command door (one-tap verdicts from the phone)

The kernel door (`POST /ingest/mobile-bridge`, bearer key from the Plugins
page) already enforces the per-plugin bearer key, a 64 KB body cap and a
daily rate cap. Because this door moves HUMAN verdicts, the plugin adds a
second factor: the `X-Mobile-Token` header must carry the
`mobile_device_token` secret. No token set → the door is **inert** (every
delivery refused + audited). That is deliberate: a leaked webhook URL
alone must never move a decision.

```bash
curl -X POST https://your-instance/ingest/mobile-bridge \
  -H "Authorization: Bearer <plugin key>" \
  -H "X-Mobile-Token: <device token>" \
  -H "Content-Type: application/json" \
  -d '{"op":"hitl_resolve","approval_id":12,"approved":true,"by":"pixel-8"}'
```

Verdicts are attributed `mobile:<device>` in the journal — the audit trail
always shows that a phone moved the decision.

```bash
curl -X POST https://your-instance/ingest/mobile-bridge \
  -H "Authorization: Bearer <plugin key>" \
  -H "X-Mobile-Token: <device token>" \
  -H "Content-Type: application/json" \
  -d '{"op":"run_action","action":"dash_health","name":"mobile-1703-tap"}'
```

`run_action` is allowlisted twice — the action must be in the catalogue
(`mobile_visible: true`) and the agent must be the configured default or
in `mobile_allow_agents`. The run is a REAL kernel task: quotas, the kill
switch and HITL pauses inside the tree all stay in force, and the daily
task cap (`AIA_PLUGIN_TASKS_PER_DAY`) applies.

Ops: `ping` (liveness), `hitl_resolve`, `run_action`. Anything else is
refused and audited.

## How the app executes an action (the /api/v1 path)

The catalogue carries a `run` template per action (`act` + `params`). The
app merges the form values into `params` and:

1. `POST /api/v1/tasks` with `{agent_id, name, tree: run}` — the kernel
   answers with the task id;
2. `GET /api/v1/tasks/{task_id}/runs` — poll until the run finishes;
3. the Approvals screen uses `GET /api/v1/approvals` and
   `POST /api/v1/approvals/{id}/verdict` directly.

> Today the runs payload carries status and error but not the full action
> output — returning payloads to external clients is the kernel's
> External Agent Door, planned as **1.3.12** (the `*.*.*2+` kernel-touching
> mask). Until then, mobile reads stay status-level and the rich output
> lands in the journal, which `log_search` / `mobile_summary` can surface.
> `mobile_catalog` already returns the JSON shape the door will serve.

## Configuration (Plugins page)

| Key | Default | Meaning |
|---|---|---|
| secret `mobile_device_token` | *(empty)* | Second factor for the command door. Empty = door inert. Generate with `python3 -c "import secrets; print(secrets.token_urlsafe(24))"`. |
| `mobile_default_agent_id` | *(empty)* | Agent `run_action` runs as when the caller does not pin one. Empty = unpinned runs refused. |
| `mobile_allow_agents` | *(empty)* | Extra agent ids the caller may pin explicitly. Comma-separated. |
| `mobile_prompt_clip` | `160` | Approval prompts are clipped to this many characters so phone cards stay readable (40–400). |
| `mobile_require_token` | `true` | Set `false` only for a closed local network — then the kernel bearer key alone opens the door. Not recommended. |

## Extending the catalogue

Ship a catalogue entry with your plugin or edit this one: add an object to
`actions` with a unique `action` (must match the real action name), a
`group` id, `title`, `subtitle`, a user-friendly `tooltip`, an optional
`form` (fields: `text` / `bool` / `int` / `select`, each with `key`,
`title`, `help`) and the `run` template (`act` must equal the action id).
The plugin validates all of that at load — a malformed catalogue degrades
the plugin at discovery, never ships broken UI to the phone.

Keep destructive actions OUT of the catalogue: the phone is for
approvals, status and light reads. Reincarnation, token revocation, log
wipes and friends stay on the desktop panel on purpose.

## Security notes

- Read-only actions: `mobile_*` never mutate anything; the door's
  `run_action` launches tasks that go through every kernel guard.
- Two factors on the door: kernel bearer key + device token.
- Allowlist-only: catalogue actions and agents are pinned by the admin,
  never chosen freely by the caller.
- Attribution: verdicts are recorded `mobile:<device>`; tasks carry a
  `mobile:`-prefixed name; every refusal lands in the event bell.
- No secrets in logs: the token is never echoed, errors are clipped.
