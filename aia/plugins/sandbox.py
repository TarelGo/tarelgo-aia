"""TarelGo AIA — Plugin Sandbox (Plugin API 2.3, v1.3.3): subprocess mode.

A plugin whose manifest declares `sandbox: true` runs OUT-OF-PROCESS in a
separate Python interpreter, talking to the kernel over line-delimited
JSON on stdin/stdout (JSON-RPC style). The kernel keeps the same plugin
contract (hooks, actions, events) — the only difference is WHERE the code
runs. In-process stays the default and the recommended mode; the sandbox
is an opt-in isolation layer for plugins the admin wants extra distance
from the kernel (see SECURITY.md).

Isolation layers (Linux, stdlib only — no new dependencies):

  - PROCESS BOUNDARY: the plugin module is imported by a clean child
    interpreter (isolated mode: no inherited PYTHON* env vars, no user
    site-packages); the kernel package `aia` is NOT importable there, so
    a sandbox plugin cannot touch the kernel database at all.
  - RESOURCE LIMITS (resource.setrlimit, set before the plugin loads):
    RLIMIT_AS (address space ≈ MemoryMax), RLIMIT_CPU (CPUQuota — the OS
    raises SIGXCPU), RLIMIT_FSIZE (file size cap — SIGXFSZ) and
    RLIMIT_NOFILE. Breach = the child dies = the parent marks the plugin
    DEGRADED and journals the kill; the kernel itself never feels it.
  - WALL CLOCK: every IPC call (hook or action) has the same timeout the
    in-process path uses; a hung child is SIGKILLed (whole process group)
    and the plugin degrades.
  - SECRETS: the child receives ONLY the plugin's declared, decrypted
    secret values on its STDIN handshake — never via environment or argv,
    so they are invisible to `ps` and /proc/<pid>/environ. An undeclared
    key raises PermissionDenied inside the child like in the kernel.
  - AUDIT HOOK (PEP 578, installed after the module loads): filesystem
    access outside the plugin dir + its data dir + interpreter paths is
    refused (reading /etc/passwd or a foreign .env fails loudly), fresh
    subprocess/fork/exec is refused, `import aia`/`import ctypes` is
    refused, and outbound sockets are restricted to the hosts the plugin
    declares in permissions.network (DNS resolution of anything else is
    refused).

Protocol (stdin/stdout of the child, one JSON object per line):

  parent -> child   {"id": n, "op": "on_load"|"on_action"|"on_error"|
                              "on_unload"|"on_ingest"|"event", "payload": {...}}
  child  -> parent  {"id": n, "ok": bool, "detail": str}          (reply)
  child  -> parent  {"op": "log", "level": ..., "msg": ...}       (notify)
                    {"op": "emit", "event": ..., "data": {...}}
                    {"op": "subscribe", "event": ...}

Notifications are dispatched by the parent as they arrive (log -> event
bell, emit -> kernel bus, subscribe -> kernel bus subscription that
forwards matching envelopes back to the child through a bounded pump
thread — the emitter's thread never blocks on a sandbox call).

Fail-loud rule: if the sandbox subsystem is unavailable (AIA_SANDBOX=0,
non-POSIX platform, missing resource module), a plugin with
`sandbox: true` REFUSES TO LOAD with an explicit error — it never falls
back to a quiet in-process launch. Plugin with `sandbox: true` also may
not declare hook-chain hooks (`hooks:`) in v1: the chain runs in-process
by design; actions + events are the sandbox surface.

Deliberate limits (honest scope for v1):
  - This is hardening for ACCIDENTS and casual misuse, not a VM: a
    determined attacker with arbitrary code execution inside the child
    still fights a Python audit hook, not a hypervisor. Install plugins
    you trust — the sandbox simply makes accidents survivable.
  - One request in flight per plugin (lock-step IPC); events queue
    bounded (drop-oldest, 100).
"""
import json
import os
import pathlib
import queue
import signal
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from .. import config, db
from . import events as events_mod

CHILD = pathlib.Path(__file__).resolve().parent / "sandbox_child.py"

# The bounded per-host event pump: bus envelopes are forwarded to the
# child on their own thread so the emitter stays non-blocking.
_PUMP = ThreadPoolExecutor(max_workers=2, thread_name_prefix="aia-sbx-pump")
_EVENT_QUEUE_CAP = 100
_EVENT_CALL_TIMEOUT_S = 5

# Auditable lifecycle signals (security-audit 1.3 subscribes to these).
EV_LAUNCHED = "custom.sandbox.spawned"      # v1.3.3 contract name
EV_REFUSED = "custom.sandbox.refused"       # fail-closed load refusal
EV_KILLED = "custom.sandbox.killed"
EV_LIMIT = "custom.sandbox.limit_exceeded"


class SandboxUnavailable(RuntimeError):
    """The sandbox subsystem cannot run on this machine/instance."""


class SandboxDead(RuntimeError):
    """The child process died while a call was in flight."""


def available() -> tuple[bool, str]:
    """Can this instance run sandbox plugins at all? Fail-loud pairing:
    load() refuses sandbox plugins with the returned reason."""
    if not getattr(config, "PLUGIN_SANDBOX_ON", True):
        return False, "the sandbox subsystem is off (AIA_PLUGIN_SANDBOX=0)"
    if os.name != "posix":
        return False, f"unsupported platform {os.name!r} (POSIX only)"
    try:
        import resource  # noqa: F401 — availability probe
    except ImportError:
        return False, "the resource module is unavailable on this platform"
    if not CHILD.exists():
        return False, f"sandbox child bootstrap not found: {CHILD}"
    if not sys.executable:
        return False, "no python interpreter available"
    return True, ""


def jsonable(obj, _depth: int = 0) -> dict:
    """Round-trip an arbitrary kernel object (run_ctx, params) through
    JSON so it can cross the pipe; unserializable leaves become strings."""
    if _depth > 6:
        return {"_": "…too deep"}
    try:
        return json.loads(json.dumps(obj, default=str))
    except (TypeError, ValueError):
        return {"_": "unserializable"}


def _exit_reason(returncode: int | None) -> str:
    """Human-readable death reason from a negative exit code (signal)."""
    rc = returncode or 0
    if rc == -int(signal.SIGXCPU):
        return "CPU quota exceeded (SIGXCPU)"
    if rc == -int(signal.SIGKILL):
        return "killed (SIGKILL — memory limit / wall clock / admin)"
    if rc == -int(signal.SIGSEGV):
        return "crashed (SIGSEGV)"
    if rc == -int(signal.SIGXFSZ):
        return "file size limit exceeded (SIGXFSZ)"
    if rc < 0:
        try:
            return f"crashed by signal {-rc}"
        except ValueError:
            return f"exited rc={rc}"
    return f"exited rc={rc}"


class SandboxHost:
    """One live sandbox child process, one per sandbox plugin.

    Lifecycle: start() spawns + handshakes + waits for the module to
    load; call() exchanges one request/reply (lock-step, notifications
    dispatched inline); kill()/shutdown() tear it down. Every death
    (timeout, rlimit breach, segfault, EOF) sets death_reason, flips
    alive off, fires the on_death callback exactly once and journals
    custom.sandbox.killed — the manager then marks the plugin degraded.
    """

    def __init__(self, name: str, spec: dict):
        self.name = name
        self.spec = spec
        self.proc: subprocess.Popen | None = None
        self.alive = False
        self.death_reason = ""
        self.on_death = None              # callback(reason) — set by manager
        self._io = threading.Lock()       # one request in flight
        self._seq = 0
        self._q: queue.Queue = queue.Queue()   # parsed child messages (str | None=EOF)
        self._pump_queue: list = []       # bounded FIFO of bus envelopes
        self._pump_lock = threading.Lock()
        self._dropped_events = 0
        self._stderr_lines = 0

    # ------------------------------------------------------------ launch
    def start(self) -> None:
        ok, why = available()
        if not ok:
            raise SandboxUnavailable(why)
        hosts = self.spec.get("permissions", {}).get("network") or []
        mem_mb = max(32, int(getattr(config, "PLUGIN_SANDBOX_MEMORY_MB",
                                     config.SANDBOX_MAX_MB)))
        cpu_sec = max(2, int(getattr(config, "PLUGIN_SANDBOX_CPU_SEC",
                                     config.SANDBOX_CPU_SEC)))
        fsize_mb = max(1, int(config.SANDBOX_FSIZE_MB))
        argv = [sys.executable, "-I", str(CHILD),
                str(config.PLUGINS_DIR / self.name),
                str((config.DATA_DIR / "plugins" / self.name).resolve()),
                str(mem_mb), str(cpu_sec), str(fsize_mb),
                json.dumps(hosts)]
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "LANG": "C.UTF-8"}
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, cwd="/",
            start_new_session=True, text=True, encoding="utf-8")
        threading.Thread(target=self._drain_stderr, daemon=True,
                         name=f"aia-sbx-{self.name}-stderr").start()
        # Handshake on stdin (NOT env/argv): config values + the plugin's
        # own decrypted secrets only. Invisible to ps and /proc/<pid>/environ.
        handshake = {
            "plugin": self.name,
            "entry": self.spec.get("entry") or "plugin.py",
            "actions": [{"name": a["name"], "function": a["function"]}
                        for a in self.spec.get("actions", [])],
            "config": self._config_snapshot(),
            "secrets": self._secret_snapshot(),
        }
        try:
            self.proc.stdin.write(json.dumps(handshake) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self.kill(f"handshake failed: {exc}")
            raise SandboxUnavailable(f"handshake failed: {exc}") from exc
        self.alive = True
        threading.Thread(target=self._reader, daemon=True,
                         name=f"aia-sbx-{self.name}-read").start()
        # Wait for {"op":"ready"} (module loaded) or death, bounded.
        deadline = time.monotonic() + max(2, config.PLUGIN_HOOK_TIMEOUT_S)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.kill("load timed out")
                raise SandboxUnavailable("child did not report ready in time")
            try:
                raw = self._q.get(timeout=remaining)
            except queue.Empty:
                continue
            if raw is None:
                raise SandboxUnavailable(
                    f"child died during load: {self.death_reason or _exit_reason(self.proc.poll())}")
            try:
                msg = json.loads(raw)
            except (ValueError, TypeError):
                continue
            if not isinstance(msg, dict):
                continue
            if msg.get("op") == "ready":
                self._audit(EV_LAUNCHED, {"plugin": self.name,
                                          "mem_mb": mem_mb, "cpu_sec": cpu_sec})
                db.event("info", "sandbox",
                         f"plugin '{self.name}' runs sandboxed "
                         f"(pid {self.proc.pid}, mem {mem_mb} MB, "
                         f"cpu {cpu_sec}s, hosts {hosts or 'none'})")
                return
            if msg.get("op") == "load_error":
                self.shutdown()
                raise SandboxUnavailable(
                    f"child failed to load the plugin: {str(msg.get('error'))[:200]}")
            self._dispatch_notification(msg)

    def _reader(self) -> None:
        """The ONLY stdout reader: parses lines into the queue; None on EOF.
        Callers block on the queue — the watchdog timer guarantees that a
        hung child turns into a kill (EOF) instead of a hung parent."""
        try:
            for line in self.proc.stdout:
                self._q.put(line)
        except (OSError, ValueError):
            pass
        self._q.put(None)   # EOF: the pipe is closed (child died/closed)

    def _config_snapshot(self) -> dict:
        """Declared, non-secret config values (default or admin-edited)."""
        out = {}
        for c in self.spec.get("permissions", {}).get("config", []):
            key = c["key"]
            out[key] = db.kv_get(f"plugin_config:{self.name}:{key}",
                                 c.get("default", ""))
        return out

    def _secret_snapshot(self) -> dict:
        """ONLY the declared secrets, decrypted at handshake time, sent
        over the local stdin pipe — never env, never argv, nothing else."""
        from .. import crypto
        out = {}
        for key in self.spec.get("permissions", {}).get("secrets", []):
            token = db.kv_get(f"plugin_secret:{self.name}:{key}")
            if token:
                try:
                    out[key] = crypto.decrypt(token)
                except Exception:  # noqa: BLE001 — a broken secret is a missing one
                    out[key] = ""
        return out

    # --------------------------------------------------------------- io
    def call(self, op: str, payload: dict, timeout: float) -> tuple[bool, str]:
        """One lock-step request/reply. The watchdog kills the whole
        process group on timeout (wall-clock fuse). Returns (ok, detail);
        a dead child yields (False, sandbox killed: ...)."""
        with self._io:
            if not self.alive:
                return False, (f"sandbox of '{self.name}' is not running "
                               f"({self.death_reason or 'dead'})")
            self._seq += 1
            req_id = self._seq
            timer = threading.Timer(timeout, self._watchdog, args=(op, timeout))
            timer.daemon = True
            timer.start()
            try:
                self.proc.stdin.write(json.dumps({"id": req_id, "op": op,
                                                  "payload": payload}) + "\n")
                self.proc.stdin.flush()
                reply = self._read_reply(req_id)
            except SandboxDead as exc:
                return False, str(exc)
            except (OSError, ValueError) as exc:
                self._mark_dead(_exit_reason(self.proc.poll()))
                return False, f"sandbox io failed: {exc}"
            finally:
                timer.cancel()
            return bool(reply.get("ok")), str(reply.get("detail", ""))

    def _read_reply(self, req_id: int) -> dict:
        """Pull messages until the reply with our id; notifications dispatch
        inline. EOF (child died) raises SandboxDead with the exit reason.
        Blocks on the queue — safe: the watchdog kills a hung child and EOF
        wakes this loop."""
        while True:
            msg = self._q.get()
            if msg is None:
                reason = self.death_reason or \
                    _exit_reason(self.proc.poll() if self.proc else None)
                self._mark_dead(reason)
                raise SandboxDead(f"sandbox of '{self.name}' died: {reason}")
            try:
                parsed = json.loads(msg)
            except (ValueError, TypeError):
                continue  # corrupt line — skip, keep waiting for the reply
            if parsed.get("id") == req_id:
                return parsed
            self._dispatch_notification(parsed)

    def _watchdog(self, op: str, timeout: float) -> None:
        if self.alive:
            self.kill(f"wall-clock timeout: {op} exceeded {timeout:.0f}s")

    def _dispatch_notification(self, msg: dict) -> None:
        op = msg.get("op")
        if op == "log":
            level = msg.get("level") if msg.get("level") in ("info", "warn", "error") else "info"
            db.event(level, "sandbox",
                     f"[{self.name}] {str(msg.get('msg', ''))[:400]}")
        elif op == "emit":
            event = str(msg.get("event") or "")
            declared = self.spec.get("events") or []
            if event in declared and event.startswith("custom."):
                events_mod.emit(event, msg.get("data") or {})
            else:
                db.event("warn", "sandbox",
                         f"plugin '{self.name}' tried to emit undeclared "
                         f"event '{event}' — dropped")
        elif op == "subscribe":
            event = str(msg.get("event") or "")
            if event in (self.spec.get("events") or []):
                events_mod.subscribe(self.name, event, self._event_entry)
            else:
                db.event("warn", "sandbox",
                         f"plugin '{self.name}' tried to subscribe to "
                         f"undeclared event '{event}' — dropped")
        # unknown ops are ignored (forward compatibility)

    # ------------------------------------------------------------ events
    def _event_entry(self, envelope: dict) -> None:
        """Kernel bus -> bounded queue -> pump thread -> child. The emitter
        NEVER blocks on a sandbox child (drop-oldest, counted)."""
        with self._pump_lock:
            if len(self._pump_queue) >= _EVENT_QUEUE_CAP:
                self._pump_queue.pop(0)
                self._dropped_events += 1
            self._pump_queue.append(envelope)
        _PUMP.submit(self._pump_one)

    def _pump_one(self) -> None:
        while True:
            with self._pump_lock:
                if not self._pump_queue or not self.alive:
                    return
                envelope = self._pump_queue.pop(0)
            if self._io.locked():
                # an action/hook call is in flight — re-queue (bounded) and
                # try later; an event must NEVER interrupt or kill a live
                # action call
                with self._pump_lock:
                    if len(self._pump_queue) >= _EVENT_QUEUE_CAP:
                        self._pump_queue.pop(0)
                        self._dropped_events += 1
                    self._pump_queue.append(envelope)
                time.sleep(0.1)
                continue
            ok, detail = self.call("event", {"envelope": envelope},
                                   timeout=_EVENT_CALL_TIMEOUT_S)
            if not ok and not self.alive:
                return   # death was reported by the call path

    # ------------------------------------------------------------- death
    def _mark_dead(self, reason: str) -> None:
        """Idempotent death bookkeeping + one audit line + one callback."""
        if not self.alive and self.death_reason:
            return
        self.alive = False
        self.death_reason = reason or "unknown"
        self._audit(EV_KILLED, {"plugin": self.name,
                                "reason": self.death_reason})
        db.event("warn", "sandbox",
                 f"plugin '{self.name}' sandbox process died: "
                 f"{self.death_reason}")
        cb = self.on_death
        if cb:
            try:
                cb(self.death_reason)
            except Exception:  # noqa: BLE001 — the callback must not spread
                pass

    def kill(self, reason: str) -> None:
        """SIGKILL the whole process group now (wall-clock watchdog /
        admin path) and record why."""
        if self.proc is not None:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        self._mark_dead(reason)

    def shutdown(self) -> None:
        """Polite teardown after on_unload: close stdin, wait, SIGKILL."""
        if self.proc is None:
            return
        self.alive = False
        self.death_reason = self.death_reason or "shutdown"
        try:
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, OSError):
                pass
            try:
                self.proc.wait(timeout=2)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ stderr
    def _drain_stderr(self) -> None:
        """Tracebacks of the child land in the event bell (bounded: the
        first 200 lines per host life) — usable logs, no log flooding."""
        try:
            for raw in self.proc.stderr:
                if self._stderr_lines >= 200:
                    break
                line = raw.strip()[:400]
                if line:
                    self._stderr_lines += 1
                    db.event("error", "sandbox",
                             f"[{self.name}] {line}")
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------- audit
    def _audit(self, event: str, data: dict) -> None:
        try:
            events_mod.emit(event, data)
        except Exception:  # noqa: BLE001 — audit must never break the host
            pass
