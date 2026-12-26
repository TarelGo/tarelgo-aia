# example-hello (free reference plugin, Plugin API >= 1.2)
**Version:** 1.1.0 · **License:** MIT · **Author:** TarelGo

The minimal, deliberately boring reference plugin for TarelGo AIA. It does
one safe thing: registers the `hello_ping` action, greets the event bell on
load and says goodbye on unload. Ships **disabled** — enable it from the
Plugins page to watch the whole loop in action.

- Purpose: a live skeleton for your own plugin. Every concept from
  [PLUGIN_API.md](https://github.com/TarelGo/tarelgo-aia/blob/main/docs/PLUGIN_API.md)
  is here in miniature — the `plugin.yaml` manifest, the `on_load` /
  `on_unload` hooks, action registration with declared parameters.
- Permissions: no network, no secrets, no filesystem — the safest possible
  starting point to copy from. Since pack v1.1.0 (Plugin API 1.2) it
  declares one admin-editable config key, `greeting`, **with a `tip:`** —
  the hover tooltip pattern every config field on the Plugins page uses.
- Actions: `hello_ping` writes a hello line into the event bell. No side
  effects, no network. Without a `message` param it uses the `greeting`
  config value.

## Install

1. The plugin ships bundled with TarelGo AIA (folder `plugins/example-hello/`).
   You can also grab the freshest copy from the free companion repo
   [TarelGo/tarelgo-aia-plugins](https://github.com/TarelGo/tarelgo-aia-plugins)
   and drop the folder into your `plugins/` directory.
2. AIA admin panel → **Settings → Plugins** → enable `example-hello`.
3. Optionally set the `greeting` config field (hover the field — the
   `tip:` from the manifest explains the format; this works for every
   plugin since Plugin API 1.2).
4. Add the `hello_ping` action to any action tree (or run it from a test
   task) and watch the event bell.

## Write your own

Copy the folder, rename the plugin in `plugin.yaml`, declare your
permissions and actions, then walk through the full spec in
[PLUGIN_API.md](https://github.com/TarelGo/tarelgo-aia/blob/main/docs/PLUGIN_API.md):
capability scopes, Fernet-encrypted secrets, config forms, hard timeouts
and the *degraded* flag.

## License

MIT — (c) 2026 TarelGo ecosystem. See [LICENSE](LICENSE).

**Powered by TarelGo** — [tarelgo.com](https://tarelgo.com)


## Usage

```json
{"act": "hello_ping", "params": {}}
```

See `plugin.yaml` for the full parameter contract of every action.
