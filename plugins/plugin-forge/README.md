# TarelGo Forge — the visual plugin constructor

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

The Smithy of the Pride: drag blocks on a canvas, press **Export**, get a
ready plugin package for TarelGo AIA (Plugin API `>=2.1`).

```
Trigger ──> Action ──> HITL ──> End        (the canvas)
   │
   └─ Export ──> plugin.yaml + main.py + SKILL.md + tests + LICENSE
                 + MANIFEST.json (sha256 of every file)
```

## What it is

- **Canvas** (vanilla JS + SVG, zero dependencies, no CDN, ~30 KB raw /
  ~8 KB gzip): palette, drag-and-drop, port wiring, pan/zoom, minimap,
  inspector, inline validation, undo/redo, autosave every 30 s, dark theme,
  keyboard map (Del, Ctrl+Z/Y, Ctrl+S, Space+drag pan, wheel zoom).
- **Thin kernel mount** (`aia/web/routes_forge.py`): serves the page and a
  small JSON API under the hidden panel — session + CSRF enforced by the
  kernel Guard, graph JSON travels as a form field so the CSRF contract is
  untouched. No `/api/*` surface (that prefix belongs to OAuth).
- **Core** (`forge_core.py`): validation + Jinja2 generation, shared by the
  plugin actions and the panel routes.

## What the plugin adds to Action Trees

| Action | Params | Result |
|--------|--------|--------|
| `forge_validate` | `graph` (canvas JSON) | `forge_findings` + `forgeable` |
| `forge_generate` | `graph`, `overwrite` | package written into `forge-out/<name>/` (fs jail) |

## Security posture (the Forge contract)

1. **Graphs are data.** Generation happens ONLY through Jinja2 templates
   (`SandboxedEnvironment` + `StrictUndefined`); user text crosses into
   generated Python as JSON-escaped literals; no eval, no exec, and the
   generated code is never executed server-side.
2. **Path traversal is impossible by construction**: graph names follow the
   kernel plugin-name discipline (`^[a-z][a-z0-9-]{1,31}$`), and the write
   re-checks a resolved-prefix containment assertion anyway.
3. **Auto-HITL**: a reachable `side_effect: true` action without a
   `wait_approval` on its path is a validation ERROR (fail-safe reject).
4. **Injection screening**: description / labels / messages / expressions are
   scanned for prompt-injection patterns before they may reach a generated
   SKILL.md (agents read that file).
5. **Permissions coverage**: the graph's declared permissions must cover the
   nodes' needs (connect/http → network, hitl → approvals, memory → fs).
6. **Privilege split**: the plugin writes only inside its fs jail
   (`forge-out/`). Installing into `plugins/` is a kernel-route decision
   behind the admin session + CSRF and the `allow_install_into_plugins`
   switch (default **off**), never overwrites without Force, and is audited.
7. **Audited**: every save, export and install lands in the event bell
   (who, name, path, manifest hash); the supply-chain guard fingerprints
   installed plugins as usual.

## Config (Plugins page)

| Key | Default | Meaning |
|-----|---------|---------|
| `allow_install_into_plugins` | `false` | allow Install to write into `plugins/` (never overwrites without Force) |
| `max_nodes` | `200` | node cap per graph |
| `publisher_id` | `tarelgo` | label written into MANIFEST.json / SKILL.md (trust comes from keys, not labels) |

Kill switch: `TARELGO_FORGE=0` hides the whole `/forge` surface in one flag.

## Standards interop

- generated `SKILL.md` speaks the **`tarelgo-skill/1.0`** format;
- **Trail** button exports the graph as **`tarelgo-trail/1.0`** JSON
  (github.com/TarelGo/tarelgo-standards);
- generated skeletons reference **`tarelgo-connect/1.0`** for service calls.

## Templates

`adapter`, `tool`, `trigger`, `memory`, `bridge`, `channel` — each generates
a runnable skeleton: every Forge node becomes a marked, safe-to-run block
(log + stage in `flow`), side effects are pre-gated behind
`ctx.approval_request`, and `TODO(Forge)` marks where your logic goes.

## Tests

`python3 -m pytest plugins/plugin-forge/tests/test_plugin_forge.py` —
manifest validity, all-template generation, auto-HITL refusal, path
traversal, duplicate names, injection refusal, cycle rule, plugin action
round-trip, panel route smoke (session + CSRF).
