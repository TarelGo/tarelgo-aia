# Plugin API

A plugin is a folder with a `plugin.yaml` manifest and a single Python
entry point. The manifest declares what the plugin is, what it may do, and
which actions it registers; the Python file implements those actions and
the lifecycle hooks.

**The kernel stays thin. Everything optional is a plugin.**

Current Plugin API version: **1.1** (v0.3.1 of AIA).

---

## Directory structure

```
plugins/
└── my-plugin/
    ├── plugin.yaml
    ├── plugin.py
    └── README.md
```

The folder name is the plugin id. A plugin without `plugin.yaml` is
ignored. A plugin with a malformed manifest is rejected with a clear error
on the Plugins page.

---

## Manifest (`plugin.yaml`)

```yaml
name: my-plugin
version: 1.0.0
api: ">=1.0"
entry: plugin.py

description: One line that shows on the Plugins page.
author: Your Name <you@example.com>
license: MIT

permissions:
  network: [api.example.com, api.other.com]
  secrets: [token, chat_id]
  fs: false
  config: true
  approvals: false

actions:
  - name: my_action
    description: does one thing
    function: action_my_action
  - name: my_other
    description: does another
    function: action_my_other
```

### Fields

| Field | Required | Meaning |
|---|---|---|
| `name` | yes | Plugin id; must match the folder name |
| `version` | yes | Semver of the plugin itself |
| `api` | yes | Plugin API range you require (`>=1.0`, `>=1.1`, `<2.0`) |
| `entry` | yes | Python file to load |
| `description` | recommended | One line for the UI |
| `author` | optional | Attribution in the UI |
| `license` | recommended | MIT for free plugins |
| `permissions` | yes | See below — must be declared, even if empty |
| `actions` | optional | List of action registrations |

---

## Permissions

Every capability must be declared. There is no implicit access.

### `network`

Outbound HTTP allowlist. `ctx.http()` (see below) refuses any host that is
not listed here.

```yaml
permissions:
  network: [api.telegram.org]
```

An **empty list** means the plugin can make no outbound HTTP calls at all.
This is the correct default for pure-logic plugins.

### `secrets`

Names of secrets the plugin may read. Each name is a Fernet-encrypted key in
the plugin's own namespace (`plugin.<plugin-name>.<secret-name>`), managed
via the config form on the Plugins page. Secrets are decrypted only at call
time — never held in memory long-term, never written to logs.

```yaml
permissions:
  secrets: [bot_token, chat_id]
```

### `fs`

Filesystem access. `false` = sandboxed, no file I/O. If you really need
file access (rare), `true` opens a scoped directory under
`data/plugins/<plugin-name>/`.

```yaml
permissions:
  fs: false
```

### `config`

If `true`, the manifest may define a `config:` block and the UI will
render a settings form. Users fill it in; values are stored as secrets.

```yaml
permissions:
  config: true

config:
  - key: bot_token
    label: Bot token
    type: password
    required: true
  - key: chat_id
    label: Chat / channel id
    type: text
    required: true
  - key: allowed_users
    label: Allowed user ids (comma-separated)
    type: text
    required: false
```

### `approvals`

If `true`, the plugin may register a **HITL transport** — meaning it can
receive verdicts on pending `wait_approval` actions and pass them to the
interpreter. This is what the `telegram-approval` and `discord-approval`
plugins use.

```yaml
permissions:
  approvals: true
```

Only one plugin of each transport type should be enabled at a time. Verdict
application is serialized across transports, so enabling two is safe but
noisy.

---

## Hooks

Hooks are optional functions in `plugin.py`. They are looked up by name on
the module.

| Hook | When |
|---|---|
| `on_load(ctx)` | Plugin enabled or kernel startup with plugin already enabled |
| `on_unload(ctx)` | Plugin disabled or kernel shutdown |
| `on_pause(ctx)` | Kernel paused (kill switch) |
| `on_resume(ctx)` | Kernel resumed |
| `on_error(ctx, exc)` | Uncaught exception inside a plugin action |

Every hook runs on a worker pool with a **hard timeout** (default 30s). A
hung hook marks the plugin `degraded` and returns control to the kernel.

Hooks must be idempotent. There is no guarantee that `on_load` and
`on_unload` are paired 1:1 over the plugin's lifetime.

---

## Action registration

Each action in `actions:` maps to a Python function via `function:`. The
function is:

```python
def action_my_action(ctx, params: dict) -> tuple[bool, str]:
    """Return (success, message)."""
    ...
```

- `ctx` is the plugin context (see below).
- `params` is the `params` dict from the action tree node.
- Return `(True, "reason")` on success, `(False, "reason")` on failure.

The `reason` string is written to the run journal and shown to the
operator. **Every user-visible effect must be attributable** — include
what happened, where, and (if applicable) on whose behalf.

### Example

```yaml
# plugin.yaml
actions:
  - name: hello_ping
    description: writes a hello line into the event bell
    function: action_hello_ping
```

```python
# plugin.py
def action_hello_ping(ctx, params):
    name = params.get("name", "world")
    ctx.events.push(f"hello, {name}")
    return True, f"greeted {name}"
```

Then any action tree can use it:

```json
{"act": "hello_ping", "params": {"name": "Architect"}}
```

---

## Plugin context (`ctx`)

The context object is passed to hooks and actions. It exposes a **closed**
set of capabilities — you cannot reach the database, the filesystem, or the
network except through it.

### `ctx.log`

```python
ctx.log.info("something happened")
ctx.log.warn("something looks off")
ctx.log.error("something failed")
```

Logs are written to the plugin's own namespace and appear in the Journal
under the plugin id.

### `ctx.http`

```python
resp = ctx.http.get("https://api.example.com/thing")
resp = ctx.http.post(url, json={"k": "v"}, headers={"X-Foo": "bar"})
```

Locked to the hosts declared in `permissions.network`. Any other host
raises `PermissionError`. Default timeout 15s; a `timeout=` kwarg is
honored up to 60s.

### `ctx.secrets`

```python
token = ctx.secrets.get("bot_token")
```

Returns the decrypted value of a secret in `permissions.secrets`. Returns
`None` if the secret is not set. Never cache the value outside the
function — it will not survive a plugin reload.

### `ctx.config`

```python
chat_id = ctx.config.get("chat_id")
```

Non-secret config values (text fields that aren't marked `password`).
Stored alongside secrets but returned in clear.

### `ctx.events`

```python
ctx.events.push("some message", level="info")
```

Pushes an event into the bell. Visible on the Events page.

### `ctx.approvals`

Only available if `permissions.approvals: true`.

```python
ctx.approvals.post(
    approval_id=12,
    text="Reply to thread {thread_id}?",
    actions=[("approve", "✅"), ("reject", "❌")],
)
```

Posts a pending approval to your transport. When a user clicks a button,
your plugin calls:

```python
ctx.approvals.verdict(approval_id=12, verdict="approve", by="user:12345")
```

The `by` string is recorded in the journal. **Never trust an identity you
cannot attribute** — the plugin is responsible for verifying the user id
against its own allowlist before passing the verdict.

---

## Timeouts and the `degraded` flag

Every plugin call (hook or action) runs under a hard timeout. If a plugin
exceeds it or raises an uncaught exception:

1. The kernel catches it.
2. The plugin is marked `degraded` in the registry.
3. A clear reason is returned to the run — `(False, "plugin X timed out")`.
4. The run continues according to its tree's `IF` / `OR` logic.
5. The Plugins page shows a red **degraded** badge.

A degraded plugin stays degraded until an explicit reload from the UI.
Degradation never escalates to the kernel — the herd keeps grazing even
if one plugin is broken.

---

## Versioning

- **Plugin API** (`api:` in manifest) follows semver: `MAJOR.MINOR`.
- `>=1.0` means "works on API 1.0 and any 1.x, but not 2.0".
- `>=1.1` means "requires a feature introduced in API 1.1" — see the
  changelog in the AIA README.
- A plugin with an unmet `api:` range is disabled automatically with a
  clear error.

---

## Rules for free plugins

The free plugin pack at
[TarelGo/tarelgo-aia-plugins](https://github.com/TarelGo/tarelgo-aia-plugins)
follows a house ruleset. Contributed plugins must comply:

- **Manifest-driven.** No monkey-patching, no `sys.path` tricks.
- **Stdlib only.** No third-party dependencies. If you need a library,
  write a minimal client in stdlib.
- **Empty or minimal network allowlist.** A plugin that doesn't need
  network access declares `network: []`.
- **Attributable effects.** Every user-visible string in the journal names
  the chat user, the target, or the source.
- **README in international English.** No exceptions.
- **MIT license.**
- **`Signed-off-by:` in every commit** (DCO).

The fastest way to start is to copy
[`example-hello`](https://github.com/TarelGo/tarelgo-aia-plugins/tree/main/plugins/example-hello)
— it is the smallest complete plugin and passes all the rules above.

---

## Debugging

Enable verbose plugin logging:

```env
AIA_PLUGIN_LOG=debug
```

Logs appear under **Journal → Plugin** in the admin panel, tagged with the
plugin id. A `degraded` badge on the Plugins page always has a reason —
click it to see the traceback.

The `tarelgo plugin` CLI (v0.3.0+) gives you the same information from a
terminal:

```bash
tarelgo plugin list
tarelgo plugin info my-plugin
tarelgo plugin enable my-plugin
tarelgo plugin disable my-plugin
```

---

## Future

Plugin API 1.1 is the current stable baseline. Plugin API 2.0 (planned, no
date) will add:

- Multi-step plugin callbacks (background jobs owned by a plugin)
- Structured `ctx.http` retries with backoff
- Optional plugin-shipped frontend fragments

Backward compatibility within 1.x is guaranteed.

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)