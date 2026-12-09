# example-hello (free reference plugin, Plugin API >= 1.0)

The minimal, deliberately boring reference plugin for TarelGo AIA. It does
one safe thing: registers the `hello_ping` action, greets the event bell on
load and says goodbye on unload. Ships **disabled** — enable it from the
Plugins page to watch the whole loop in action.

- Purpose: a live skeleton for your own plugin. Every concept from
  [PLUGIN_API.md](https://github.com/TarelGo/tarelgo-aia/blob/main/docs/PLUGIN_API.md)
  is here in miniature — the `plugin.yaml` manifest, the `on_load` /
  `on_unload` hooks, action registration with declared parameters.
- Permissions: none. Empty network allowlist, no secrets, no filesystem
  access — the safest possible starting point to copy from.
- Actions: `hello_ping` writes a hello line into the event bell. No side
  effects, no network, nothing to configure.

## Install

1. The plugin ships bundled with TarelGo AIA (folder `plugins/example-hello/`).
   You can also grab the freshest copy from the free companion repo
   [TarelGo/tarelgo-aia-plugins](https://github.com/TarelGo/tarelgo-aia-plugins)
   and drop the folder into your `plugins/` directory.
2. AIA admin panel → **Settings → Plugins** → enable `example-hello`.
3. Add the `hello_ping` action to any action tree (or run it from a test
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
