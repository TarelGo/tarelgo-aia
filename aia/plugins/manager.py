"""TarelGo AIA — PluginManager: discover, load, unload, degrade.

Design rules (v0.3.0, "thin kernel, thick plugins"):

- A plugin is a folder in AIA_PLUGINS_DIR with plugin.yaml + entry module.
- Discovery never executes code; loading happens only for enabled plugins.
- Every hook and every plugin action runs on a small shared worker pool
  with a hard timeout. A hung or crashing plugin is flagged `degraded` —
  it can never take the kernel down.
- Actions registered by plugins are wrapped: on timeout/crash the run
  receives (False, reason) and the plugin is marked degraded.
- Master switch AIA_PLUGINS=0 disables the whole subsystem (kill path).
"""
import importlib.util
import json
import secrets as pysecrets
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError

from .. import config, crypto, db
from ..engine import actions as actions_mod
from . import events as events_mod
from . import sandbox as sandbox_mod
from . import spec as spec_mod
from .context import PluginContext

# Small shared pool: hooks and plugin actions run here so the caller
# (scheduler thread / run thread) stays in control of the clock.
EXEC = ThreadPoolExecutor(max_workers=4, thread_name_prefix="aia-plugin")


class LoadedPlugin:
    __slots__ = ("name", "spec", "module", "ctx", "sandbox")

    def __init__(self, name, spec, module, ctx, sandbox=None):
        self.name = name
        self.spec = spec
        self.module = module
        self.ctx = ctx
        # sandbox: None = in-process (the classic mode); a sandbox_mod
        # handle = this plugin runs in its own subprocess (kernel 1.3.3).
        self.sandbox = sandbox


class PluginManager:
    def __init__(self):
        self._loaded: dict[str, LoadedPlugin] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------ helpers
    def _manifest_path(self, name: str):
        return config.PLUGINS_DIR / name / "plugin.yaml"

    def _set_row(self, name: str, *, status: str | None = None, error: str | None = None,
                 spec: dict | None = None, enabled: int | None = None) -> None:
        fields, args = ["updated_at=datetime('now')"], []
        if status is not None:
            fields.append("status=?"); args.append(status)
        if error is not None:
            fields.append("error=?"); args.append(error[:400])
        if enabled is not None:
            fields.append("enabled=?"); args.append(enabled)
        if spec is not None:
            fields += ["version=?", "api=?", "summary=?", "permissions=?", "actions=?"]
            args += [spec["version"], spec["api"], spec["description"],
                     json.dumps(spec["permissions"]), json.dumps(spec["actions"])]
        args.append(name)
        db.ex(f"UPDATE plugins SET {', '.join(fields)} WHERE name=?", args)

    def _upsert_manifest(self, spec: dict) -> None:
        existing = db.one("SELECT enabled, status FROM plugins WHERE name=?", [spec["name"]])
        if not existing:
            # v0.6.0: a manifest may ship default_on: true — the plugin is
            # enabled on FIRST discovery (fresh database). The admin's
            # disable decision is never overridden by later rescans.
            enabled = 1 if spec.get("default_on") else 0
            db.ex(
                "INSERT INTO plugins(name,version,api,summary,permissions,actions,enabled,status) "
                "VALUES(?,?,?,?,?,?,?,'discovered')",
                [spec["name"], spec["version"], spec["api"], spec["description"],
                 json.dumps(spec["permissions"]), json.dumps(spec["actions"]), enabled],
            )
            if enabled:
                db.event("info", "plugin",
                         f"plugin '{spec['name']}' ships default_on: true — enabled on discovery")
        else:
            # refresh manifest facts; keep admin's enabled intent untouched
            self._set_row(spec["name"], status=None, error="", spec=spec)

    def _call_hook(self, plugin: LoadedPlugin, hook: str, *args) -> str:
        """Run one hook with a timeout. Returns '' on success, else reason.
        A sandboxed plugin answers over IPC: the same wall-clock budget
        applies, and a hung child is KILLED, never waited on."""
        if plugin.sandbox is not None:
            try:
                ipc_args = [{"__ctx__": True} if isinstance(a, PluginContext)
                            else a for a in args]
                plugin.sandbox.call("hook",
                                    {"name": hook, "args": ipc_args},
                                    timeout=config.PLUGIN_HOOK_TIMEOUT_S)
                return ""
            except sandbox_mod.SandboxTimeout as exc:
                reason = f"hook {hook} timed out — sandbox killed: {exc}"
            except sandbox_mod.SandboxExceeded as exc:
                reason = f"hook {hook} exceeded the CPU budget — sandbox killed: {exc}"
            except sandbox_mod.SandboxDead as exc:
                reason = f"hook {hook} lost the sandbox: {exc}"
            except sandbox_mod.SandboxError as exc:
                reason = f"hook {hook} failed in sandbox: {exc}"
            self._mark_degraded(plugin.name, reason)
            return reason
        fn = getattr(plugin.module, hook, None)
        if not callable(fn):
            return ""  # all hooks are optional
        try:
            fut = EXEC.submit(fn, *args)
            fut.result(timeout=config.PLUGIN_HOOK_TIMEOUT_S)
            return ""
        except FuturesTimeoutError:
            reason = f"hook {hook} timed out after {config.PLUGIN_HOOK_TIMEOUT_S}s"
        except Exception as exc:  # noqa: BLE001 — plugin bugs must not spread
            reason = f"hook {hook} crashed: {type(exc).__name__}: {exc}"
        self._mark_degraded(plugin.name, reason)
        return reason

    # ---------------------------------------------------------- discovery
    def discover(self) -> list[dict]:
        """Scan the plugins dir and upsert rows. Never executes plugin code."""
        results = []
        if not config.PLUGINS_DIR.exists():
            return results
        with self._lock:
            for child in sorted(config.PLUGINS_DIR.iterdir()):
                if not child.is_dir() or not (child / "plugin.yaml").exists():
                    continue
                folder = child.name
                try:
                    p = spec_mod.parse(child / "plugin.yaml")
                except spec_mod.PluginSpecError as exc:
                    db.ex(
                        "INSERT INTO plugins(name,summary,status,error) VALUES(?,?,?,?) "
                        "ON CONFLICT(name) DO UPDATE SET status='error', error=excluded.error, "
                        "updated_at=datetime('now')",
                        [folder, "", "error", f"invalid manifest: {exc}"],
                    )
                    results.append({"name": folder, "ok": False, "error": str(exc)})
                    continue
                if p["name"] != folder:
                    db.ex(
                        "INSERT INTO plugins(name,summary,status,error) VALUES(?,?,?,?) "
                        "ON CONFLICT(name) DO UPDATE SET status='error', error=excluded.error, "
                        "updated_at=datetime('now')",
                        [folder, "", "error",
                         f"manifest name '{p['name']}' does not match folder name '{folder}'"],
                    )
                    results.append({"name": folder, "ok": False,
                                    "error": "manifest name does not match folder name"})
                    continue
                entry_exists = (child / p["entry"]).exists()
                self._upsert_manifest(p)
                if not entry_exists:
                    self._set_row(p["name"], status="error",
                                  error=f"entry file {p['entry']} not found")
                    results.append({"name": p["name"], "ok": False,
                                    "error": f"entry file {p['entry']} not found"})
                    continue
                results.append({"name": p["name"], "ok": True, "error": ""})
        return results

    def catalog(self) -> list[dict]:
        """The public bundled-plugin catalog, parsed straight from the
        manifests (never executes plugin code, never touches the database).

        One number to rule the docs: the /api/v1/plugins door, /api/v1/me
        and the doc drift-guard tests all read THIS, so a README or
        PLUGINS.md count that falls behind the code fails a test instead
        of drifting for a week unnoticed."""
        out: list[dict] = []
        if not config.PLUGINS_DIR.exists():
            return out
        for child in sorted(config.PLUGINS_DIR.iterdir()):
            if not child.is_dir() or not (child / "plugin.yaml").exists():
                continue
            try:
                p = spec_mod.parse(child / "plugin.yaml")
            except spec_mod.PluginSpecError:
                continue  # a broken manifest is not catalog material
            out.append({
                "name": p["name"],
                "version": p["version"],
                "summary": p["description"],
                "actions": [a["name"] for a in p["actions"]],
                "default_on": bool(p.get("default_on", False)),
                "sandbox": bool(p.get("sandbox", False)),
            })
        return out

    # ------------------------------------------------------- load/unload
    def load(self, name: str) -> tuple[bool, str]:
        with self._lock:
            if name in self._loaded:
                return True, "already loaded"
            if not config.PLUGINS_ON:
                return False, "plugin system is off (AIA_PLUGINS=0)"
            row = db.one("SELECT * FROM plugins WHERE name=?", [name])
            if not row:
                return False, "plugin not discovered — press Rescan"
            # v1.2.0: the Federation Core IS this kernel — the federation
            # plugins (tarelgo-hub etc.) load like any other. They still ship
            # disabled (default_on: false) and are enabled deliberately.
            if not row["enabled"]:
                return False, "plugin is disabled — enable it first"
            try:
                p = spec_mod.parse(self._manifest_path(name))
            except spec_mod.PluginSpecError as exc:
                self._set_row(name, status="error", error=str(exc))
                return False, f"invalid manifest: {exc}"

            path = config.PLUGINS_DIR / name / p["entry"]

            # Kernel 1.3.3: the sandbox branch. A plugin with `sandbox: true`
            # runs in its own subprocess — a hung/killed/OOM child degrades
            # the PLUGIN, the kernel lives; the fail-closed refusal path
            # never falls back to a silent in-process run.
            if p.get("sandbox"):
                return self._load_sandboxed(name, p)

            try:
                modname = f"aia_plugin_{name.replace('-', '_')}"
                plugin_spec = importlib.util.spec_from_file_location(modname, path)
                if plugin_spec is None or plugin_spec.loader is None:
                    raise ImportError(f"cannot import {path}")
                module = importlib.util.module_from_spec(plugin_spec)
                sys.modules[modname] = module
                plugin_spec.loader.exec_module(module)
            except Exception as exc:  # noqa: BLE001
                self._set_row(name, status="error",
                              error=f"import failed: {type(exc).__name__}: {exc}")
                return False, f"import failed: {exc}"

            # register declared actions BEFORE on_load so hooks can use them
            registered = []
            for a in p["actions"]:
                fn = getattr(module, a["function"], None)
                if not callable(fn):
                    self._rollback(name, registered)
                    self._set_row(name, status="error",
                                  error=f"action function {a['function']}() not found")
                    return False, f"action function {a['function']}() not found"
                try:
                    actions_mod.register_plugin_action(
                        name, a["name"], self.wrap_action(name, fn))
                except ValueError as exc:
                    self._rollback(name, registered)
                    self._set_row(name, status="error", error=str(exc))
                    return False, str(exc)
                registered.append(a["name"])

            ctx = PluginContext(name, p["permissions"], events=p.get("events") or [])
            plugin = LoadedPlugin(name, p, module, ctx)
            self._loaded[name] = plugin
            from . import hooks as hooks_mod
            hooks_mod.forget_degraded(name)
            err = self._call_hook(plugin, "on_load", ctx)
            if err:
                self.unload(name, silent=True)
                self._set_row(name, status="error", error=err)
                events_mod.emit("plugin.failed", {"plugin": name, "reason": err[:200]})
                return False, err
            self._set_row(name, status="loaded", error="", spec=p)
            events_mod.emit("plugin.loaded",
                            {"plugin": name, "version": p["version"],
                             "hooks": p["hooks"], "priority": p["priority"],
                             "on_failure": p["on_failure"]})
            db.event("info", "plugin",
                     f"plugin '{name}' v{p['version']} loaded "
                     f"({len(p['actions'])} action(s), perms: {json.dumps(p['permissions'])})")
            return True, "loaded"

    # --------------------------------------------------- sandbox branch (1.3.3)
    def _load_sandboxed(self, name: str, p: dict) -> tuple[bool, str]:
        """Load a `sandbox: true` plugin in its own subprocess. Every
        failure here is fail-closed: the plugin is refused/degraded, the
        kernel never falls back to a silent in-process run."""
        data_dir = str(config.DATA_DIR / "plugins" / name)
        registered: list[str] = []
        handle = None
        try:
            handle, bridge = sandbox_mod.spawn(
                name, p, data_dir,
                log_sink=lambda level, msg: db.event(
                    level if level in ("info", "warn", "error") else "info",
                    "plugin", f"[{name}] {msg}"))
        except sandbox_mod.SandboxError as exc:
            self._set_row(name, status="error", error=str(exc)[:400])
            events_mod.emit("plugin.failed", {"plugin": name,
                                              "reason": str(exc)[:200]})
            return False, str(exc)
        try:
            for a in p["actions"]:
                try:
                    actions_mod.register_plugin_action(
                        name, a["name"], self._wrap_sandbox_action(name, handle, a["name"]))
                except ValueError as exc:
                    self._rollback(name, registered)
                    handle.kill(f"action registration failed: {exc}")
                    self._set_row(name, status="error", error=str(exc))
                    return False, str(exc)
                registered.append(a["name"])
            module = sandbox_mod.SandboxModuleProxy(handle, p["hooks"])
            plugin = LoadedPlugin(name, p, module, bridge.ctx, sandbox=handle)
            self._loaded[name] = plugin
            from . import hooks as hooks_mod
            hooks_mod.forget_degraded(name)
            # on_load already ran inside the child during the load round trip.
            self._set_row(name, status="loaded", error="", spec=p)
            events_mod.emit("plugin.loaded",
                            {"plugin": name, "version": p["version"],
                             "hooks": p["hooks"], "priority": p["priority"],
                             "on_failure": p["on_failure"], "sandbox": True})
            db.event("info", "plugin",
                     f"plugin '{name}' v{p['version']} loaded SANDBOXED "
                     f"(subprocess, {len(p['actions'])} action(s), "
                     f"mem {config.PLUGIN_SANDBOX_MEMORY_MB}MB, "
                     f"cpu {config.PLUGIN_SANDBOX_CPU_SEC}s/call)")
            return True, "loaded (sandboxed)"
        except Exception as exc:  # noqa: BLE001 — fail-closed cleanup
            self._rollback(name, registered)
            if handle is not None:
                handle.kill(f"load failed: {exc}")
            self._loaded.pop(name, None)
            self._set_row(name, status="error",
                          error=f"sandbox load failed: {exc}"[:400])
            return False, f"sandbox load failed: {exc}"

    def _wrap_sandbox_action(self, owner: str, handle, action_name: str):
        """The sandbox action contract: one IPC round trip per call, bounded
        wall-clock + CPU budget; a breach kills the child and degrades the
        plugin — never the kernel."""
        def wrapper(params: dict, run_ctx: dict):
            if owner not in self._loaded:
                return False, f"plugin '{owner}' is not loaded"
            try:
                result = handle.call(
                    "action",
                    {"function": self._sandbox_function(owner, action_name),
                     "name": action_name, "params": params or {},
                     "run_ctx": run_ctx or {}},
                    timeout=config.PLUGIN_ACTION_TIMEOUT_S)
                return bool(result.get("ok")), result.get("detail")
            except sandbox_mod.SandboxTimeout as exc:
                self._mark_degraded(owner, f"action timed out — killed: {exc}")
                return False, f"plugin '{owner}' action timed out (sandbox killed)"
            except sandbox_mod.SandboxExceeded as exc:
                self._mark_degraded(owner, f"action CPU exceeded — killed: {exc}")
                return False, f"plugin '{owner}' action exceeded the CPU budget"
            except sandbox_mod.SandboxDead as exc:
                self._mark_degraded(owner, f"action lost the sandbox: {exc}")
                return False, f"plugin '{owner}' sandbox died"
            except sandbox_mod.SandboxError as exc:
                self._mark_degraded(owner, f"action failed: {exc}")
                return False, f"plugin '{owner}' action failed: {exc}"
        wrapper.__name__ = f"plugin_{owner}_action"
        return wrapper

    def _sandbox_function(self, owner: str, action_name: str) -> str:
        """The child-side function name of a declared action (the manifest
        contract: function: action_<name> unless overridden)."""
        try:
            row = db.one("SELECT actions FROM plugins WHERE name=?", [owner])
            actions_json = dict(row)["actions"] if row else "[]"
            for a in json.loads(actions_json or "[]"):
                if a.get("name") == action_name:
                    return a.get("function") or f"action_{action_name}"
        except (ValueError, TypeError):
            pass
        return f"action_{action_name}"

    def _rollback(self, owner: str, registered: list[str]) -> None:
        for a in registered:
            actions_mod.unregister_plugin_action(owner, a)

    def unload(self, name: str, silent: bool = False) -> tuple[bool, str]:
        with self._lock:
            plugin = self._loaded.pop(name, None)
            for a in self.declared_actions(name):
                actions_mod.unregister_plugin_action(name, a)
            events_mod.unsubscribe_plugin(name)
            if plugin is not None:
                err = self._call_hook(plugin, "on_unload", plugin.ctx)
                if err and not silent:
                    db.event("warn", "plugin", f"plugin '{name}' unloaded with: {err}")
                if plugin.sandbox is not None:
                    plugin.sandbox.terminate()
            if not silent:
                self._set_row(name, status="discovered", error="")
                db.event("info", "plugin", f"plugin '{name}' unloaded")
            events_mod.emit("plugin.unloaded", {"plugin": name})
            return True, "unloaded"

    def enable(self, name: str) -> tuple[bool, str]:
        # v1.2.0: the federation plugins ship disabled (default_on: false)
        # and CAN be enabled — this is the Federation Core kernel now.
        row = db.one("SELECT name FROM plugins WHERE name=?", [name])
        if not row:
            return False, "plugin not discovered"
        self._set_row(name, enabled=1)
        ok, msg = self.load(name)
        if not ok:
            self._set_row(name, enabled=0)
        return ok, msg

    def disable(self, name: str) -> tuple[bool, str]:
        self._set_row(name, enabled=0)
        return self.unload(name)

    def _mark_degraded(self, name: str, reason: str) -> None:
        self._set_row(name, status="degraded", error=reason)
        db.event("warn", "plugin", f"plugin '{name}' DEGRADED: {reason}")
        events_mod.emit("plugin.failed", {"plugin": name, "reason": reason[:200]})

    # ------------------------------------------------------ capabilities
    def set_secret(self, name: str, key: str, value: str) -> None:
        declared = self.declared_secrets(name)
        if key not in declared:
            raise ValueError(f"secret '{key}' is not declared in plugin.yaml of '{name}'")
        db.kv_set(f"plugin_secret:{name}:{key}", crypto.encrypt(value))

    def secret_mask(self, name: str, key: str) -> str:
        token = db.kv_get(f"plugin_secret:{name}:{key}")
        return crypto.mask(crypto.decrypt(token))

    def declared_secrets(self, name: str) -> list[str]:
        row = db.one("SELECT permissions FROM plugins WHERE name=?", [name])
        if not row:
            return []
        try:
            return json.loads(row["permissions"] or "{}").get("secrets") or []
        except ValueError:
            return []

    # ------------------------------------------------------------- config
    def declared_config(self, name: str) -> list[dict]:
        row = db.one("SELECT permissions FROM plugins WHERE name=?", [name])
        if not row:
            return []
        try:
            return json.loads(row["permissions"] or "{}").get("config") or []
        except ValueError:
            return []

    def set_config_values(self, name: str, values: dict) -> list[str]:
        """Store declared, non-secret config keys for a plugin. Unknown keys
        are rejected — the manifest is the only source of truth."""
        declared = {c["key"] for c in self.declared_config(name)}
        if not declared:
            raise ValueError(f"plugin '{name}' declares no config keys")
        saved = []
        for key, value in (values or {}).items():
            if key not in declared:
                raise ValueError(f"config key '{key}' is not declared in plugin.yaml of '{name}'")
            db.kv_set(f"plugin_config:{name}:{key}", str(value)[:200])
            saved.append(key)
        return saved

    def declared_actions(self, name: str) -> list[str]:
        row = db.one("SELECT actions FROM plugins WHERE name=?", [name])
        if not row:
            return []
        try:
            return [a["name"] for a in json.loads(row["actions"] or "[]")]
        except ValueError:
            return []

    def _perm_flag(self, name: str, flag: str) -> bool:
        row = db.one("SELECT permissions FROM plugins WHERE name=?", [name])
        if not row:
            return False
        try:
            return bool(json.loads(row["permissions"] or "{}").get(flag))
        except ValueError:
            return False

    # ------------------------------------------------------- ingest (1.4)
    def ingest_key(self, name: str, rotate: bool = False) -> str:
        """Per-plugin bearer key for the public /ingest/<name> door (API 1.4).
        Generated on first use, Fernet-encrypted at rest; only plugins whose
        manifest declares permissions.ingest get one. The admin copies the
        full webhook URL from the Plugins page."""
        if not self._perm_flag(name, "ingest"):
            raise ValueError(f"plugin '{name}' has no ingest permission")
        kv = f"ingest_key:{name}"
        if not rotate:
            token = db.kv_get(kv)
            if token:
                return crypto.decrypt(token)
        key = pysecrets.token_urlsafe(24)
        db.kv_set(kv, crypto.encrypt(key))
        return key

    def ingest(self, name: str, event: dict) -> tuple[bool, str]:
        """Deliver one inbound webhook to the plugin's on_ingest hook
        (API 1.4). Runs on the shared plugin worker pool with the hook
        timeout; a hung or crashing hook degrades the plugin — never the
        kernel. Returns (ok, detail)."""
        plugin = self._loaded.get(name)
        if plugin is None:
            return False, "plugin is not loaded"
        if not plugin.spec["permissions"].get("ingest"):
            return False, "plugin has no ingest permission"
        err = self._call_hook(plugin, "on_ingest", plugin.ctx, event)
        if err:
            return False, err
        return True, "accepted"

    # ------------------------------------------------------------ queries
    def loaded_sorted(self) -> list[LoadedPlugin]:
        """Loaded plugins in the API 2.0 hook-chain order: manifest priority
        first (lower runs earlier), plugin name as the stable tie-break."""
        with self._lock:
            return sorted(self._loaded.values(),
                          key=lambda p: (p.spec.get("priority", 500), p.name))

    def known_action(self, name: str) -> str | None:
        """Which discovered plugin declares this action (loaded or not)."""
        rows = db.q("SELECT name, actions FROM plugins WHERE status!='error'")
        for r in rows:
            try:
                declared = [a["name"] for a in json.loads(r["actions"] or "[]")]
            except ValueError:
                continue
            if name in declared:
                return r["name"]
        return None

    def loaded_names(self) -> list[str]:
        return list(self._loaded.keys())

    def is_loaded(self, name: str) -> bool:
        return name in self._loaded

    # ------------------------------------------------------------ wrapper
    def wrap_action(self, owner: str, fn):
        """Wrap a raw plugin function into the kernel action contract:
        (params, run_ctx) -> (ok, detail), never raises, bounded in time."""
        def wrapper(params: dict, run_ctx: dict):
            if owner not in self._loaded:
                return False, f"plugin '{owner}' is not loaded"
            try:
                fut = EXEC.submit(fn, params or {}, run_ctx)
                ok, detail = fut.result(timeout=config.PLUGIN_ACTION_TIMEOUT_S)
                return bool(ok), detail
            except FuturesTimeoutError:
                self._mark_degraded(owner,
                                    f"action timed out after {config.PLUGIN_ACTION_TIMEOUT_S}s")
                return False, f"plugin '{owner}' action timed out"
            except Exception as exc:  # noqa: BLE001 — a failing plugin action never kills a run
                reason = f"{type(exc).__name__}: {exc}"[:250]
                self._mark_degraded(owner, f"action crashed: {reason}")
                plugin = self._loaded.get(owner)
                if plugin is not None:
                    self._call_hook(plugin, "on_error", plugin.ctx,
                                    {"action": getattr(fn, "__name__", "?"), "error": reason})
                return False, f"plugin '{owner}' action failed: {reason}"
        wrapper.__name__ = f"plugin_{owner}_action"
        return wrapper

    # ------------------------------------------------------------ startup
    def startup(self) -> None:
        """App boot: discover manifests, load everything enabled."""
        if not config.PLUGINS_ON:
            db.event("info", "plugin", "plugin system is off (AIA_PLUGINS=0)")
            return
        try:
            self.discover()
            for row in db.q("SELECT name FROM plugins WHERE enabled=1"):
                ok, msg = self.load(row["name"])
                if not ok:
                    db.event("warn", "plugin", f"startup load of '{row['name']}' failed: {msg}")
        except Exception as exc:  # noqa: BLE001 — plugins must never block boot
            db.event("error", "plugin", f"plugin startup failed: {exc}")

    def shutdown(self) -> None:
        for name in list(self._loaded.keys()):
            try:
                self.unload(name, silent=True)
            except Exception:
                pass


manager = PluginManager()
