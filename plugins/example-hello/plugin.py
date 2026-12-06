"""TarelGo AIA — example plugin (Plugin API 1.0).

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
  actions reach ctx.log / ctx.http / ctx.secret / ctx.data_path.
"""


def on_load(ctx):
    global CTX
    CTX = ctx
    ctx.log("info", "example-hello loaded — try the hello_ping action in any tree")


def on_unload(ctx):
    ctx.log("info", "example-hello unloaded — goodbye from the herd")


def action_hello_ping(params, run_ctx):
    msg = (params.get("message") or "Hello from the plugin herd!") \
        .replace("{text}", run_ctx.get("llm_output", ""))[:200]
    ctx = globals().get("CTX")
    if ctx is None:
        return False, "plugin context is not initialized"
    ctx.log("info", f"[{run_ctx.get('agent_name', 'AIKI')}] {msg}")
    return True, msg


CTX = None
