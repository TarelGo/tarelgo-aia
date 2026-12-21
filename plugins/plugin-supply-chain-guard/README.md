# plugin-supply-chain-guard — the supply-chain watcher

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Pins a SHA-256 fingerprint of every loaded plugin's **manifest + entry file**
at first sight (`hashes.json` in the fs jail) and re-checks on every
`plugin.loaded` event: a silent plugin change between restarts is exactly how
a compromised plugin ships. It also reviews each manifest's declared
permissions statically and flags the risky combos: `network + secrets`,
`fs + network`, `ingest` without approvals context, `tasks + network`.

![plugin-supply-chain-guard — plugin card in the admin panel](../../docs/screenshots/plugins/plugin-supply-chain-guard.png)

It cannot un-load a plugin (the kernel owns loading) — it makes the change
**LOUD, recorded and attributed**.

| Action | What it does |
|---|---|
| `supply_report` | Current pins, drift findings, permission review results |
| `supply_repin` | Re-pin fingerprints after a deliberate plugin update |

## How it watches

- Events: `plugin.loaded`, `plugin.failed` — every load is re-fingerprinted
  against the pins; drift becomes `custom.supplychain.changed`.
- Permission review lands as structured findings for `security-audit`
  (`custom.supplychain.review`).
- **watch** (default): records + alerts. **strict**: a hash drift becomes an
  error-level event — you asked for pinning, you get it loud.

## Permissions

| Permission | Value |
|---|---|
| `network` / `secrets` / `ingest` | none |
| `fs` | yes — `hashes.json` + bounded state in the plugin jail |
| hooks | none (event-driven) |

## Config (Plugins page)

- **mode** — `watch` (default) or `strict`.
- **watch_dirs** — extra plugin folders (comma-separated, relative to the
  plugins dir) to fingerprint alongside the kernel's loaded set.

Ships **default on** (Wave S4 security finale). After a deliberate plugin
update, run `supply_repin` — that is the whole update ceremony.

## Example

Call `supply_report` from a Trail node (the action description: The pinned fingerprint: per plugin — manifest hash, entry hash, permission review verdict, drift status -> facts.supply_report).
Accepts a params object — every accepted key is listed in the manifest
and on the Plugins page:

```json
{"act": "supply_report", "params": {}}
```

The action answers in the pack-wide contract shape
`(ok: bool, detail: str)` — a refusal is a data response, never a
crash. See `plugin.yaml` for all 2 action(s) and
`CHANGELOG.md` for the version history.
