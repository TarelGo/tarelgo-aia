# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — example plugin (Plugin API 1.2).

The smallest complete plugin. Contract:

- The manager calls on_load(ctx) / on_unload(ctx); every hook receives the
  PluginContext as its only argument. All hooks are optional and must
  answer within AIA_PLUGIN_HOOK_TIMEOUT seconds.
- Action functions have the same signature as kernel actions:
  fn(params: dict, run_ctx: dict) -> (ok: bool, detail: str)
  They run on the plugin worker pool with AIA_PLUGIN_ACTION_TIMEOUT seconds;
  a timeout or crash marks the plugin degraded and returns (False, reason)
  to the run — it never kills the kernel.
- Store your PluginContext in a module global at on_load; that is how your
  actions reach ctx.log / ctx.http / ctx.secret / ctx.config / ctx.data_path.
- v0.3.5 (API 1.2): config keys in plugin.yaml may carry a `tip:` — the
  Plugins page shows it as a hover tooltip next to the field. This plugin
  declares the `greeting` config key with a tip as the reference example.
"""

DEFAULT_GREETING = "Hello from the plugin herd!"


def on_load(ctx):
    global CTX
    CTX = ctx
    ctx.log("info", "example-hello loaded — try the hello_ping action in any tree")


def on_unload(ctx):
    ctx.log("info", "example-hello unloaded — goodbye from the herd")


def _greeting() -> str:
    ctx = globals().get("CTX")
    if ctx is None:
        return DEFAULT_GREETING
    try:
        return ctx.config("greeting") or DEFAULT_GREETING
    except Exception:  # noqa: BLE001 — config is a convenience, never a hard dependency
        return DEFAULT_GREETING


def action_hello_ping(params, run_ctx):
    ctx = globals().get("CTX")
    if ctx is None:
        return False, "plugin context is not initialized"
    msg = (params.get("message") or _greeting()) \
        .replace("{text}", run_ctx.get("llm_output", ""))[:200]
    ctx.log("info", f"[{run_ctx.get('agent_name', 'AIKI')}] {msg}")
    return True, msg


CTX = None
