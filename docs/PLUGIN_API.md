# TarelGo AIA — Plugin API 1.3

Thin kernel, thick plugins. A plugin adds **action types** to Action Trees,
**hooks** to the lifecycle, and gets **scoped capabilities** (network /
secrets / fs / config / approvals / tasks / pride) through one context
object. The kernel never depends on any plugin; a hung or crashing plugin
is flagged *degraded* and can never take the kernel down.

1.1 adds `permissions.config` (admin-editable settings) and the
`approvals` transport capability for HITL verdicts from chat.
1.2 adds the `tip:` field on config keys — a hover tooltip shown next to
the field on the Plugins page (used by both official packs since v1.1.0).
1.3 (v0.4.5) adds the task/pride pair: `permissions.tasks` unlocks
`ctx.tasks_submit()` (create REAL kernel tasks + read their runs) and
`ctx.tasks_status()`; `permissions.pride` unlocks `ctx.pride_list()` (the
read-only roster). This is what let the Pro MCP gateway grow past
approvals — see its `allow_task_submit` gate for the admin-side switch.

## 1. Layout

```
plugins/
  my-plugin/
    plugin.yaml     # manifest — the only file discovery looks at
    plugin.py       # entry module (any name, declared in the manifest)
```

Drop the folder into `AIA_PLUGINS_DIR` (default `plugins/` next to the
repo root), press **Rescan** on the Plugins page, then **Enable**.
`AIA_PLUGINS=0` hard-disables the whole subsystem.

## 2. Manifest (plugin.yaml)

```yaml
name: my-plugin            # [a-z][a-z0-9-]{1,31}, must match the folder name
version: 1.0.0
api: ">=1.2"               # Plugin API constraint (only >= is supported)
description: what it does
entry: plugin.py
permissions:               # declarative capabilities
  network:                 # hostnames ctx.http() may call
    - api.example.com
  secrets:                 # keys the plugin may read via ctx.secret()
    - token
  fs: false                # private data dir data/plugins/<name>/
  approvals: false         # HITL transport: list/resolve pending verdicts
  tasks: false             # API 1.3: create kernel tasks + read their runs
  pride: false             # API 1.3: read the pride roster (agents)
  config:                  # admin-editable settings on the Plugins page
    - {key: chat_id, title: "Chat to serve", default: "", tip: "Numeric chat id; groups are negative (e.g. -100123...)"}
actions:
  - name: my_action        # new Action Tree node type, [a-z][a-z0-9_]{1,39}
    description: one line
    function: action_my_action   # callable in the entry module (default: action_<name>)
```

Unknown manifest keys are rejected — the validator is strict so typos fail
at discovery, not in production. `tip` (API 1.2+) is optional per config
key and capped at 300 characters. Actions must be globally unique; a
collision (kernel action or another plugin) aborts the load with a clear
error.

## 3. Hooks

Every hook is optional, receives the `PluginContext` as its only argument,
and must answer within `AIA_PLUGIN_HOOK_TIMEOUT` (default 15 s):

| Hook | When |
|---|---|
| `on_load(ctx)` | after import + action registration, before serving |
| `on_unload(ctx)` | on disable/shutdown; registration is already rolled back |
| `on_error(ctx, info)` | best-effort notification when an action crashes |

A hook that times out or raises marks the plugin **degraded** (amber badge
on the Plugins page) — the kernel keeps running.

## 4. Actions

```python
CTX = None

def on_load(ctx):
    global CTX
    CTX = ctx

def action_my_action(params, run_ctx):
    # params — node params from the tree
    # run_ctx — the run context: run_ctx["facts"], ["llm_output"], ["endpoint"], ...
    CTX.log("info", "doing my thing")
    return True, "short human-readable result"
```

Signature and return contract are identical to kernel actions:
`(ok: bool, detail: str)` and **never raise**. Plugin actions run on a
shared worker pool with `AIA_PLUGIN_ACTION_TIMEOUT` (default 20 s); on
timeout/crash the run receives `(False, reason)` and the plugin degrades.

Action node in a tree:

```json
{"act": "my_action", "params": {"message": "hi {text}"}}
```

`{text}` placeholders are replaced by `run_ctx["llm_output"]` the same way
kernel publish actions do it — that part is your responsibility.

## 5. Capabilities (PluginContext)

| Call | Gate |
|---|---|
| `ctx.log(level, message)` | goes to the event bell, prefixed `[plugin:<name>]` |
| `ctx.http(method, url, headers=, body=, timeout=)` | host must be in `permissions.network`; returns `{ok, status, text, error}`, never raises; response body capped at 20 KB |
| `ctx.secret(key)` | key must be in `permissions.secrets`; Fernet-decrypted only at call time; admin sets values on the Plugins page |
| `ctx.config(key)` | key must be in `permissions.config`; plain (non-secret) value from the Plugins page, falls back to the manifest default |
| `ctx.data_path(rel)` | requires `fs: true`; jailed under `data/plugins/<name>/`, traversal rejected |
| `ctx.approvals_pending()` | requires `approvals: true`; returns every pending HITL approval (id, run_id, agent_name, prompt, expires_at, ...) |
| `ctx.approval_resolve(id, approved, by=)` | requires `approvals: true`; applies one human verdict through the kernel; targeted by approval id, so a stale verdict can never hit a newer pending one; `by` is recorded verbatim (e.g. `telegram:12345`) |
| `ctx.tasks_submit(agent_id, name, tree, priority=0)` | API 1.3, requires `tasks: true`; creates a REAL task row and starts its run in a kernel-owned thread; the kernel validates the tree (depth/action fuses), requires an active agent, caps the name (120 chars) and submissions per plugin per day (`AIA_PLUGIN_TASKS_PER_DAY`, default 50); quotas, kill switch and HITL pauses inside the tree all stay in force; returns `(ok, detail)` |
| `ctx.tasks_status(task_id, limit=5)` | API 1.3, requires `tasks: true`; the last runs of one task (id, mode, status, timing, error) so a remote caller can poll what happened |
| `ctx.pride_list()` | API 1.3, requires `pride: true`; read-only roster: every agent (id, name, breed, status, tags) with its active task count |

**Trust model.** Python does not sandbox in-process code. Permissions gate
the provided capabilities and make misuse loud and auditable; they are not
a defense against deliberately hostile code. Rule: install only plugins you
have read or trust, and read `plugin.yaml` before enabling — the Plugins
page shows the declared permissions of everything you enable.

## 6. HITL: `wait_approval` (core)

The kernel ships a special action `wait_approval`. When the interpreter
reaches it, the run **pauses**: status `waiting`, the interpreter stack is
serialized into `runs.state`, and a pending approval row is created.

```json
{"act": "wait_approval",
 "params": {"prompt": "Publish this post?", "timeout_hours": 24, "via": "telegram"}}
```

- Verdicts happen on the run page (Approve / Reject) — or through a
  transport plugin that calls `ctx.approval_resolve()`. The kernel never
  depends on any chat; verdicts from chats are attributed to their user id
  in the journal (`telegram:12345`, `discord:67890`, ...).
- **Fail-safe:** when the TTL passes, nightly maintenance resolves the
  approval as **REJECT** and the tree continues down its fallback branches.
  Silence never approves an action.
- A run may contain several `wait_approval` nodes; it simply pauses again
  at the next one after a verdict.
- Dry-runs predict `wait_approval` as ok with the note "will pause the run
  for a human verdict".
- Transport plugins announce pending approvals by polling
  `ctx.approvals_pending()` on a background thread (see the bundled
  `telegram-approval` / `discord-approval` plugins as reference). Verdict
  application is serialized in the kernel — two transports racing on the
  same approval cannot double-execute the tree.

## 7. Compatibility rules

- Trees that reference a declared-but-disabled plugin action **validate**
  and journal a clear failure at run time ("belongs to plugin X which is
  disabled") — nothing crashes, nothing runs half-prepared.
- Uninstalling a plugin folder leaves old runs readable: their traces are
  stored data, not live trees.
- `api` is a hard gate: a plugin demanding `>=2.0` refuses to load on a
  1.x kernel instead of misbehaving. The bundled transport plugins demand
  `>=1.2` since pack v1.1.0 (they declare config tooltips); a plugin built
  for `>=1.0` or `>=1.1` still loads on a 1.2 kernel — the gate only
  checks that the plugin asks for no more than the kernel provides.

## 8. Publishing

Name repos `tarelgo-plugin-<name>`, MIT license, ship `plugin.yaml` +
entry module + a README with the permissions table. The bundled plugins are
the reference set: `example-hello` (minimal skeleton), `telegram-approval`
and `discord-approval` (HITL transport plugins), `mcp-bridge`
(admin-configured dynamic network targets — Streamable HTTP AND stdio —
structured results into run variables), `text-guard`, `searxng-search` and
`files-io` (the v0.4.3 free pack: config forms, secrets and the fs jail in
action), `net-doctor` and `tarelgo-logs` (the v0.4.4 free pack: own-socket
probes against admin-configured targets, rotated JSONL records in the fs
jail; v1.1 adds the `log_digest` -> Discourse report).
