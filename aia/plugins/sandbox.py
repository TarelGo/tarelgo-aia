"""TarelGo AIA — the plugin subprocess sandbox (parent side).

Kernel 1.3.3 (the sandbox wave). A plugin whose manifest declares
`sandbox: true` runs in its OWN Python process instead of inside the
kernel. The kernel keeps the clock and the authority:

- every call is a JSON-RPC round trip over stdin/stdout with a hard
  wall-clock deadline — a hung plugin is KILLED and marked degraded,
  the kernel never waits forever and never falls over with it;
- the child applies RLIMIT_AS (memory) and a lifetime RLIMIT_CPU floor
  before the plugin module is imported; the parent adds a per-call CPU
  budget (rusage delta) — a memory-hung or CPU-hung plugin dies, the
  kernel lives;
- secrets reach the child ONLY per-key over IPC, validated against the
  plugin's declared list on this side — the child's environment carries
  no kernel env and no .env, so key values never appear in
  /proc/<pid>/environ or `ps`;
- if the sandbox is unavailable (AIA_PLUGIN_SANDBOX=0), a `sandbox:
  true` plugin REFUSES to load (fail-closed) — never a silent
  in-process fallback.

Every kill, limit breach and refusal is journaled and emitted as a
`custom.sandbox.*` event so security-audit records the evidence.

Honest scope (mirrored in SECURITY.md): the sandbox bounds ACCIDENTS
(infinite loops, OOM, segfaults) and secret hygiene (environment
isolation). It is not a prison against deliberately hostile code that
reads kernel files directly by path; the whole ecosystem rule stands —
install only plugins you have read or trust.
"""
import json
import os
import pathlib
import queue
import resource
import subprocess
import sys
import threading
import time

from .. import config, db
from . import events as events_mod

# The child is launched DIRECTLY by file path — never `python -m aia...`:
# importing the package would run aia/plugins/__init__ -> manager -> config,
# and config's load_dotenv would load .env INTO THE CHILD ENVIRONMENT,
# defeating the whole secrets contract (keys must never be visible in
# /proc/<pid>/environ).
_HOST_FILE = pathlib.Path(__file__).resolve().parent / "sandbox_host.py"


class SandboxError(RuntimeError):
    """The sandbox call failed in a way the caller must handle loudly."""


class SandboxTimeout(SandboxError):
    """Wall-clock deadline breached — the child was already killed."""


class SandboxDead(SandboxError):
    """The child died (crash, OOM by its own RLIMIT_AS, SIGKILL, ...)."""


class SandboxExceeded(SandboxError):
    """Per-call CPU budget breached — the child was already killed."""


AUDIT_EVENTS = ("custom.sandbox.spawned", "custom.sandbox.exceeded",
                "custom.sandbox.killed", "custom.sandbox.refused")

_CHILD_ENV_ALLOW = ("PATH", "LANG", "LC_ALL", "PYTHONHASHSEED", "TMPDIR")


def _audit(level: str, event: str, data: dict, message: str) -> None:
    """One sandbox fact = one journal line + one bus event (security-audit
    journals the custom.sandbox.* family; null1-core archives it)."""
    try:
        db.event(level, "sandbox", message[:400])
    except Exception:  # noqa: BLE001 — audit trouble never breaks the sandbox
        pass
    try:
        events_mod.emit(event, dict(data or {}))
    except Exception:  # noqa: BLE001
        pass


class SandboxHandle:
    """One sandboxed plugin process and its request protocol.

    The protocol is strictly request/response with nested child requests:
    while waiting for the answer to OUR call, this side serves whatever
    the child asks (secret / config / http / subscribe / emit / approvals
    / tasks / pride), so a plugin that calls ctx.secret() inside an action
    never deadlocks."""

    def __init__(self, name: str, plugin_dir: str, entry: str, data_dir: str,
                 permissions: dict, declared_events: list,
                 memory_mb: int, cpu_sec: int, log_sink=None):
        self.name = name
        self.cpu_sec = cpu_sec
        self._popen: subprocess.Popen | None = None
        self._out = None
        self._req_seq = 0
        self._lines: queue.Queue = queue.Queue()
        self._stderr_tail: list[str] = []
        self._log_sink = log_sink          # (level, message) -> None
        limits = {"memory_mb": memory_mb, "cpu_lifetime_sec": 3600}
        env = {k: os.environ[k] for k in _CHILD_ENV_ALLOW if os.environ.get(k)}
        env.update({
            "HOME": data_dir,
            "AIA_SANDBOX_CHILD": "1",
            "AIA_PLUGIN_NAME": name,
        })
        self._popen = subprocess.Popen(
            [sys.executable, str(_HOST_FILE),
             name, str(plugin_dir), entry, str(data_dir),
             json.dumps(limits)],
            env=env, cwd=str(data_dir) if os.path.isdir(data_dir) else None,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, bufsize=1)
        self._out = self._popen.stdin
        threading.Thread(target=self._reader_loop, daemon=True,
                         name=f"aia-sandbox-reader-{name}").start()
        threading.Thread(target=self._drain_stderr, daemon=True,
                         name=f"aia-sandbox-stderr-{name}").start()
        self.ctx_params = {"name": name, "plugin_dir": str(plugin_dir),
                           "entry": entry, "data_dir": str(data_dir),
                           "permissions": permissions or {},
                           "events": list(declared_events or [])}

    # -------------------------------------------------------------- helpers
    @property
    def alive(self) -> bool:
        return self._popen is not None and self._popen.poll() is None

    def _drain_stderr(self) -> None:
        try:
            for line in iter(self._popen.stderr.readline, ""):
                self._stderr_tail.append(line.rstrip()[:200])
                del self._stderr_tail[:-50]
        except Exception:  # noqa: BLE001
            pass

    def _reader_loop(self) -> None:
        """The ONLY reader of the child's stdout (a dedicated thread): parsed
        lines land in the queue, so `call()` can wait with a deadline without
        fighting the TextIOWrapper's internal buffering (a select() on the
        raw fd would starve while lines sit in the buffer)."""
        try:
            for line in iter(self._popen.stdout.readline, ""):
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                self._lines.put(msg)
        except Exception:  # noqa: BLE001 — EOF/closed pipe is a normal death
            pass
        finally:
            self._lines.put({"_eof": True})

    @property
    def stderr_tail(self) -> str:
        return " | ".join(self._stderr_tail[-10:])

    def _children_cpu(self) -> float:
        ru = resource.getrusage(resource.RUSAGE_CHILDREN)
        return float(ru.ru_utime) + float(ru.ru_stime)

    def _dead_error(self) -> SandboxDead:
        code = self._popen.poll()
        tail = self.stderr_tail or "(no stderr)"
        return SandboxDead(f"sandboxed plugin '{self.name}' died "
                           f"(exit={code}) — {tail[:200]}")

    # ---------------------------------------------------------------- calls
    def call(self, method: str, params: dict, timeout: float):
        """One parent->child request with wall-clock + CPU budgets. On any
        breach the child is already dead when the exception raises."""
        if not self.alive:
            raise self._dead_error()
        self._req_seq += 1
        req_id = self._req_seq
        cpu_before = self._children_cpu()
        self._out.write(json.dumps({"id": req_id, "method": method,
                                    "params": params}, default=str) + "\n")
        self._out.flush()
        deadline = time.monotonic() + max(0.5, timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.kill(f"{method} timed out after {timeout:.0f}s")
                raise SandboxTimeout(
                    f"sandboxed plugin '{self.name}': {method} timed out "
                    f"after {timeout:.0f}s — killed")
            try:
                msg = self._lines.get(timeout=remaining)
            except queue.Empty:
                if not self.alive:
                    raise self._dead_error()
                continue
            if msg.get("_eof"):
                raise self._dead_error()
            if msg.get("notify") == "log":
                self._log(msg)
                continue
            if "req_id" in msg:
                self._serve_child_request(msg)
                continue
            if msg.get("id") == req_id:
                cpu_used = self._children_cpu() - cpu_before
                if self.cpu_sec and cpu_used > self.cpu_sec:
                    self.kill(f"CPU budget exceeded: {cpu_used:.1f}s "
                              f"> {self.cpu_sec}s")
                    raise SandboxExceeded(
                        f"sandboxed plugin '{self.name}': {method} used "
                        f"{cpu_used:.1f}s CPU > {self.cpu_sec}s — killed")
                if not msg.get("ok"):
                    raise SandboxError(str(msg.get("error") or "child refused"))
                return msg.get("result")

    def _log(self, msg: dict) -> None:
        if self._log_sink:
            try:
                self._log_sink(str(msg.get("level") or "info"),
                               str(msg.get("message") or "")[:400])
            except Exception:  # noqa: BLE001
                pass

    def _serve_child_request(self, msg: dict) -> None:
        """Nested child request — answered by the SandboxBridge (the parent
        side owns the permissions). Never raises: an unhandled child
        request gets an error answer so the child never deadlocks."""
        try:
            value, ok, error = self.bridge.serve(msg.get("method") or "",
                                                 msg.get("params") or {})
            out = {"reply_to": msg.get("req_id"), "ok": ok, "value": value}
            if error:
                out["error"] = error
        except Exception as exc:  # noqa: BLE001
            out = {"reply_to": msg.get("req_id"), "ok": False,
                   "error": f"{type(exc).__name__}: {exc}"[:200]}
        try:
            self._out.write(json.dumps(out, default=str) + "\n")
            self._out.flush()
        except Exception:  # noqa: BLE001 — the child is dying, nothing to serve
            pass

    # ----------------------------------------------------------- lifecycle
    def kill(self, reason: str) -> None:
        if self._popen is None:
            return
        if self._popen.poll() is None:
            try:
                self._popen.kill()
            except OSError:
                pass
        try:
            self._popen.wait(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        _audit("warn", "custom.sandbox.killed",
               {"plugin": self.name, "reason": reason[:200]},
               f"sandboxed plugin '{self.name}' killed: {reason}")

    def terminate(self) -> None:
        """Graceful shutdown: stdin EOF (the host exits its read loop)."""
        try:
            if self._out:
                self._out.close()
        except Exception:  # noqa: BLE001
            pass
        if self._popen is not None and self._popen.poll() is None:
            try:
                self._popen.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    self._popen.kill()
                except OSError:
                    pass


class SandboxModuleProxy:
    """Stands in for `plugin.module` in the hook chain: attribute access
    returns a forwarder that ships the call over IPC. Undeclared names
    raise AttributeError, so `getattr(module, hook, None)` stays honest
    for hooks the manifest does not declare."""

    def __init__(self, handle: SandboxHandle, declared: list):
        self._handle = handle
        self._declared = set(declared or [])

    def __getattr__(self, attr: str):
        declared = {"on_load", "on_unload", "on_error", "on_ingest"}
        hooks = getattr(self, "_declared", set())
        if attr not in hooks and attr not in declared:
            raise AttributeError(attr)
        handle = getattr(self, "_handle", None)

        def _forward(*args):
            payload = args[0] if args and isinstance(args[0], dict) else {}
            extra = args[1] if len(args) > 1 else None
            params = {"name": attr, "payload": payload}
            if extra is not None:
                params["extra"] = extra
            return handle.call("hook", params,
                               timeout=config.PLUGIN_HOOK_TIMEOUT_S)

        _forward.__name__ = f"sandbox_hook_{attr}"
        return _forward


class SandboxBridge:
    """Parent-side authority for the nested child requests: a REAL
    PluginContext does every permission check; this bridge only forwards."""

    def __init__(self, name: str, ctx, declared_events: list):
        self.name = name
        self.ctx = ctx
        self.declared_events = list(declared_events or [])
        self._subscriptions: dict[str, object] = {}

    def serve(self, method: str, params: dict) -> tuple:
        """Returns (value, ok, error)."""
        ctx = self.ctx
        if method == "secret":
            return ctx.secret(str(params.get("key") or "")), True, ""
        if method == "config":
            return ctx.config(str(params.get("key") or "")), True, ""
        if method == "http":
            return ctx.http(str(params.get("method") or "GET"),
                            str(params.get("url") or ""),
                            headers=params.get("headers") or {},
                            body=params.get("body"),
                            timeout=float(params.get("timeout") or 20.0)), True, ""
        if method == "subscribe":
            event = str(params.get("event") or "")
            if event not in self.declared_events:
                return None, False, (f"event '{event}' is not declared in the "
                                     f"manifest of plugin '{self.name}'")
            if event not in self._subscriptions:
                def shim(envelope, _event=event):
                    # The parent pushes one bus event to the child over IPC;
                    # bounded by the hook timeout, never raises into the bus.
                    try:
                        self._handle_ref.call(
                            "hook", {"name": "on_event", "event": _event,
                                     "data": envelope},
                            timeout=config.PLUGIN_HOOK_TIMEOUT_S)
                    except SandboxError as exc:
                        db.event("warn", "sandbox",
                                 f"sandboxed plugin '{self.name}' event "
                                 f"delivery failed: {exc}")
                self._subscriptions[event] = shim
                ctx.on_event(event, shim)
            return True, True, ""
        if method == "emit":
            return ctx.event_emit(str(params.get("event") or ""),
                                  params.get("data")), True, ""
        if method == "approval_request":
            return ctx.approval_request(str(params.get("prompt") or ""),
                                        params.get("ttl_hours")), True, ""
        if method == "approval_result":
            return ctx.approval_result(params.get("approval_id")), True, ""
        if method == "approvals_pending":
            return ctx.approvals_pending(), True, ""
        if method == "approval_resolve":
            value = ctx.approval_resolve(params.get("approval_id"),
                                         bool(params.get("approved")),
                                         str(params.get("by") or ""))
            return [bool(value[0]), str(value[1] or "")], True, ""
        if method == "tasks_submit":
            value = ctx.tasks_submit(params.get("agent_id"),
                                     str(params.get("name") or ""),
                                     params.get("tree") or {},
                                     params.get("priority") or 0)
            return [bool(value[0]), str(value[1] or "")], True, ""
        if method == "tasks_status":
            return ctx.tasks_status(params.get("task_id"),
                                    int(params.get("limit") or 5)), True, ""
        if method == "pride_list":
            return ctx.pride_list(), True, ""
        if method == "pride_control":
            return ctx.pride_control(str(params.get("action") or ""),
                                     str(params.get("squad") or ""),
                                     str(params.get("by") or "")), True, ""
        return None, False, f"unknown child request {method!r}"

    _handle_ref = None   # wired by spawn()

    def close(self) -> None:
        pass


def spawn(name: str, spec: dict, data_dir: str, log_sink=None) -> tuple:
    """Spawn the child and run the load round trip (import + on_load).

    Returns (handle, bridge). Raises SandboxError on any failure — the
    caller (PluginManager) turns that into the fail-closed refusal path.
    """
    if not config.PLUGIN_SANDBOX_ON:
        _audit("error", "custom.sandbox.refused",
               {"plugin": name,
                "reason": "sandbox unavailable (AIA_PLUGIN_SANDBOX=0)"},
               f"plugin '{name}' refused: sandbox:true is fail-closed — "
               f"enable the sandbox (AIA_PLUGIN_SANDBOX) or clear the flag")
        raise SandboxError(
            f"plugin '{name}' declares sandbox: true but the sandbox is "
            f"unavailable (AIA_PLUGIN_SANDBOX=0) — refusing to load it "
            f"in-process (fail-closed)")
    from .context import PluginContext
    ctx = PluginContext(name, spec["permissions"], events=spec.get("events") or [])
    bridge = SandboxBridge(name, ctx, spec.get("events") or [])
    try:
        handle = SandboxHandle(
            name=name, plugin_dir=config.PLUGINS_DIR / name, entry=spec["entry"],
            data_dir=data_dir, permissions=spec["permissions"],
            declared_events=spec.get("events") or [],
            memory_mb=config.PLUGIN_SANDBOX_MEMORY_MB,
            cpu_sec=config.PLUGIN_SANDBOX_CPU_SEC, log_sink=log_sink)
    except (OSError, ValueError) as exc:
        _audit("error", "custom.sandbox.refused",
               {"plugin": name, "reason": f"spawn failed: {exc}"},
               f"plugin '{name}' sandbox spawn failed: {exc}")
        raise SandboxError(f"sandbox spawn failed: {exc}") from exc
    bridge._handle_ref = handle
    handle.bridge = bridge
    try:
        result = handle.call("load", {"permissions": spec["permissions"],
                                      "events": spec.get("events") or []},
                             timeout=config.PLUGIN_HOOK_TIMEOUT_S)
    except SandboxError as exc:
        handle.kill(f"load failed: {exc}")
        raise
    if not isinstance(result, dict) or not result.get("ok"):
        detail = (result or {}).get("error") or "on_load refused"
        handle.kill(f"on_load failed: {detail}")
        raise SandboxError(f"on_load failed in sandbox: {detail}")
    _audit("info", "custom.sandbox.spawned",
           {"plugin": name, "pid": handle._popen.pid,
            "memory_mb": config.PLUGIN_SANDBOX_MEMORY_MB,
            "cpu_sec": config.PLUGIN_SANDBOX_CPU_SEC},
           f"sandboxed plugin '{name}' v{spec.get('version', '?')} spawned "
           f"(pid {handle._popen.pid}, mem {config.PLUGIN_SANDBOX_MEMORY_MB}MB, "
           f"cpu {config.PLUGIN_SANDBOX_CPU_SEC}s/call)")
    return handle, bridge
