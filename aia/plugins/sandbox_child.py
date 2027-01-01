"""TarelGo AIA — sandbox child bootstrap (Plugin API 2.3).

STANDALONE script: imported by NOTHING, run by aia/plugins/sandbox.py as
`python -I sandbox_child.py <plugin_dir> <data_dir> <mem_mb> <cpu_sec>
<fsize_mb> <hosts_json>`. It MUST NOT import the kernel package `aia` —
the whole point of the sandbox is that the plugin runs where the kernel
database is unreachable. `import aia` is even blocked by the audit hook
installed below.

Boot sequence:
  1. setrlimit (RLIMIT_AS / RLIMIT_CPU / RLIMIT_FSIZE / RLIMIT_NOFILE)
     BEFORE anything heavy — the limits cover the plugin's whole life.
  2. read the handshake line from stdin: plugin name, entry file, declared
     actions, admin config values, and ONLY the plugin's own decrypted
     secrets (they arrive on the local pipe — not via env/argv — so they
     are invisible to ps and /proc/<pid>/environ).
  3. import the plugin module; any crash -> {"op":"load_error"} + exit.
  4. build the sandbox PluginContext (config/secret/data_path/log/
     on_event/event_emit; approvals/tasks/pride are kernel-side powers and
     refuse loudly in sandbox v1).
  5. install the PEP 578 audit hook: filesystem outside the plugin dir +
     data dir + interpreter paths refuses; subprocess/fork/exec refuses;
     `import aia`/`import ctypes` refuses; sockets connect only to the
     hosts the manifest declares in permissions.network.
  6. serve the JSON-lines protocol: {"id", "op", "payload"} in, one
     {"id", "ok", "detail"} out; notifications (log/emit/subscribe) carry
     no id. stdout is reserved for the protocol: plugin print() is
     redirected to stderr (the parent drains it into the event bell).
"""
import json
import os
import sys

# ------------------------------------------------------------------ limits
def _apply_limits(mem_mb: int, cpu_sec: int, fsize_mb: int) -> None:
    import resource
    mem = mem_mb * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    cpu = max(1, int(cpu_sec))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 5))
    fsize = fsize_mb * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
    resource.setrlimit(resource.RLIMIT_NOFILE, (128, 128))


def _out(obj: dict) -> None:
    """Protocol write to fd 1 (raw os.write: plugin stdout was hijacked)."""
    try:
        os.write(1, (json.dumps(obj) + "\n").encode("utf-8"))
    except OSError:
        os._exit(4)   # the pipe is gone: the kernel stopped listening


def _deny(op: str, detail: str = "") -> PermissionError:
    return PermissionError(f"sandbox: {op} is not allowed"
                           + (f" ({detail})" if detail else ""))


class PermissionDenied(PermissionError):
    """Same name as the kernel's, so plugin code sees a familiar error."""


class SandboxCtx:
    """The plugin's ONLY window into the world — the same contract as the
    kernel PluginContext, minus the powers that stay in the kernel."""

    def __init__(self, plugin_name: str, hosts: list, config_map: dict,
                 secret_map: dict, declared_actions: dict):
        self.plugin_name = plugin_name
        self.permissions = {"network": list(hosts), "secrets": list(secret_map)}
        self._config = dict(config_map)
        self._secrets = dict(secret_map)
        self._actions = dict(declared_actions)     # action name -> function name
        self._subs: dict[str, list] = {}

    # ------------------------------------------------------------ log
    def log(self, level: str, message: str) -> None:
        if level not in ("info", "warn", "error"):
            level = "info"
        _out({"op": "log", "level": level, "msg": str(message)[:400]})

    # ------------------------------------------------------------- fs
    def data_path(self, rel: str = ""):
        import pathlib
        base = pathlib.Path(DATA_DIR).resolve()
        base.mkdir(parents=True, exist_ok=True)
        if not rel:
            return base
        candidate = (base / str(rel)).resolve()
        if base not in candidate.parents and candidate != base:
            raise PermissionDenied(f"path {rel!r} escapes the plugin data dir")
        candidate.parent.mkdir(parents=True, exist_ok=True)
        return candidate

    # ------------------------------------------------------------ config
    def config(self, key: str) -> str:
        if key not in self._config:
            raise PermissionDenied(
                f"config key '{key}' is not declared in plugin.yaml")
        return self._config.get(key, "")

    def secret(self, key: str) -> str:
        if key not in self._secrets:
            raise PermissionDenied(
                f"secret '{key}' is not declared in plugin.yaml of "
                f"'{self.plugin_name}'")
        return self._secrets.get(key, "")

    # ------------------------------------------------------------ events
    def on_event(self, event: str, fn) -> bool:
        if not callable(fn):
            return False
        self._subs.setdefault(event, []).append(fn)
        _out({"op": "subscribe", "event": event})
        return True

    def event_emit(self, event: str, data: dict | None = None) -> int:
        if not str(event).startswith("custom."):
            raise PermissionDenied(
                f"plugin '{self.plugin_name}' may only emit 'custom.' events "
                f"(tried: '{event}')")
        _out({"op": "emit", "event": event, "data": data or {}})
        return 1

    # ------------------------------------- kernel-side powers: refused
    def approvals_pending(self):
        raise PermissionDenied("approvals are a kernel-side power — "
                               "unavailable in the sandbox (v1)")

    def approval_resolve(self, *a, **k):
        raise PermissionDenied("approvals are a kernel-side power — "
                               "unavailable in the sandbox (v1)")

    def tasks_submit(self, *a, **k):
        raise PermissionDenied("tasks are a kernel-side power — "
                               "unavailable in the sandbox (v1)")

    def pride_list(self, *a, **k):
        raise PermissionDenied("pride is a kernel-side power — "
                               "unavailable in the sandbox (v1)")

    def http(self, method: str, url: str, *, headers=None, body=None,
             timeout: float = 20.0):
        """Declarative-allowlist HTTP, same shape as the kernel's ctx.http.
        The audit hook additionally restricts raw sockets; this helper
        keeps the (ok, status, text, error) contract plugins know."""
        try:
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
        except ValueError as exc:
            return {"ok": False, "status": 0, "text": "",
                    "error": f"bad url: {exc}"}
        if host not in self.permissions["network"]:
            raise PermissionDenied(
                f"host '{host or '?'}' is not in the network permissions of "
                f"plugin '{self.plugin_name}'")
        try:
            import httpx
            with httpx.Client(timeout=min(max(timeout, 1.0), 20.0),
                              follow_redirects=True) as c:
                r = c.request(method.upper(), url, headers=headers or {},
                              content=body if body is not None else None)
            return {"ok": 200 <= r.status_code < 300, "status": r.status_code,
                    "text": r.text[:20000], "error": ""}
        except PermissionError:
            raise
        except Exception as exc:  # noqa: BLE001 — network errors are results
            return {"ok": False, "status": 0, "text": "",
                    "error": f"{type(exc).__name__}: {exc}"}


# --------------------------------------------------------------- audit hook
def _install_audit_hook(plugin_dir: str, data_dir: str, hosts: list) -> None:
    """PEP 578 jail: loud refusals instead of silent capabilities."""
    import pathlib
    allowed_dirs = []

    def add(p):
        try:
            allowed_dirs.append(pathlib.Path(p).resolve())
        except (OSError, ValueError):
            pass

    add(plugin_dir)
    add(data_dir)
    add(sys.prefix)
    for base in ("purelib", "platlib"):
        try:
            import sysconfig
            add(sysconfig.get_path(base))
        except (ImportError, KeyError, ValueError):
            pass
    try:
        import tempfile
        add(tempfile.gettempdir())
    except ImportError:
        pass
    add("/dev")
    add("/etc/ssl")
    try:
        import certifi
        add(os.path.dirname(certifi.__file__))
    except ImportError:
        pass

    def within(p: str) -> bool:
        try:
            rp = pathlib.Path(p).resolve()
        except (OSError, ValueError):
            return False
        for base in allowed_dirs:
            if rp == base or base in rp.parents:
                return True
        return False

    # Sockets: resolve the allowed hosts ONCE at install time (before the
    # hook exists), allow loopback iff 'localhost' is declared, and let
    # connects through only to those addresses.
    allowed_ips: set = set()
    import socket
    for host in hosts:
        if host in ("localhost", "127.0.0.1", "::1"):
            allowed_ips.update({"127.0.0.1", "::1"})
            continue
        try:
            for info in socket.getaddrinfo(host, None):
                allowed_ips.add(info[4][0])
        except (socket.gaierror, OSError):
            pass   # the host resolves later or never — fail loud on connect

    def hook(event, args):
        if event == "open":
            path = args[0]
            if isinstance(path, int) or path is None:
                return
            try:
                p = os.fspath(path)
            except TypeError:
                return
            if isinstance(p, bytes):
                try:
                    p = p.decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    return
            if not isinstance(p, str) or not p:
                return
            if within(p):
                return
            raise PermissionError(
                f"sandbox: open outside the jail refused: {p}")

        if event == "os.listdir":
            path = args[0]
            p = "." if path is None else os.fspath(path)
            if isinstance(p, bytes):
                p = p.decode("utf-8", "replace")
            if not isinstance(p, str):
                return
            base = p if os.path.isabs(p) else os.path.join(os.getcwd(), p)
            if within(base):
                return
            raise PermissionError(
                f"sandbox: listdir outside the jail refused: {p}")

        if event == "socket.getaddrinfo":
            host = str(args[0] or "")
            if host in hosts or host in ("127.0.0.1", "::1"):
                return
            raise PermissionError(
                f"sandbox: DNS for '{host}' refused — hosts allowed by "
                f"plugin.yaml: {hosts or 'none'}")

        if event == "socket.connect":
            addr = args[1] if len(args) > 1 else None
            ip = addr[0] if isinstance(addr, tuple) and addr else str(addr or "")
            if ip in allowed_ips:
                return
            raise PermissionError(
                f"sandbox: connect to '{ip}' refused — hosts allowed by "
                f"plugin.yaml: {hosts or 'none'}")

        if event in ("subprocess.Popen", "os.system", "os.exec", "os.fork",
                     "os.forkpty", "os.posix_spawn", "os.spawn"):
            raise _deny("fresh subprocess/fork/exec")

        if event == "import":
            name = str(args[0] or "")
            if name == "aia" or name.startswith("aia.") \
                    or name == "ctypes" or name.startswith("ctypes."):
                raise PermissionError(
                    f"sandbox: import '{name}' is not allowed in the "
                    f"sandbox child (the kernel is unreachable here)")

    sys.addaudithook(hook)


# ------------------------------------------------------------------ runtime
PLUGIN_DIR = sys.argv[1] if len(sys.argv) > 1 else ""
DATA_DIR = sys.argv[2] if len(sys.argv) > 2 else "/tmp/aia-sandbox-data"
MEM_MB = int(sys.argv[3]) if len(sys.argv) > 3 else 256
CPU_SEC = int(sys.argv[4]) if len(sys.argv) > 4 else 60
FSIZE_MB = int(sys.argv[5]) if len(sys.argv) > 5 else 64
HOSTS = json.loads(sys.argv[6]) if len(sys.argv) > 6 else []

_apply_limits(MEM_MB, CPU_SEC, FSIZE_MB)

# stdout is the protocol; plugin print() must never corrupt it.
_real_stdout = sys.stdout
sys.stdout = sys.stderr


def _load_module(entry: str):
    import importlib.util
    path = os.path.join(PLUGIN_DIR, entry)
    modname = f"aia_sandbox_{os.path.basename(PLUGIN_DIR).replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(modname, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot import {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[modname] = module
    spec.loader.exec_module(module)
    return module


def _dispatch(ctx, module, op: str, payload: dict) -> tuple[bool, str]:
    """One kernel op -> one (ok, detail). All plugin hooks/actions run
    crash-isolated: an exception becomes a False reply, never a dead child
    (the child dies only when the OS kills it or the kernel does)."""
    if op == "on_load":
        fn = getattr(module, "on_load", None)
        if callable(fn):
            fn(ctx)
        return True, ""
    if op == "on_unload":
        fn = getattr(module, "on_unload", None)
        if callable(fn):
            fn(ctx)
        return True, ""
    if op == "on_error":
        fn = getattr(module, "on_error", None)
        if callable(fn):
            fn(ctx, payload or {})
        return True, ""
    if op == "on_ingest":
        fn = getattr(module, "on_ingest", None)
        if not callable(fn):
            return False, "plugin has no on_ingest hook"
        fn(ctx, (payload or {}).get("event") or {})
        return True, "accepted"
    if op == "on_action":
        name = str((payload or {}).get("action") or "")
        fname = ctx._actions.get(name)
        if not fname:
            return False, f"action '{name}' is not declared by this plugin"
        fn = getattr(module, fname, None)
        if not callable(fn):
            return False, f"action function {fname}() not found"
        ok, detail = fn((payload or {}).get("params") or {},
                        (payload or {}).get("run_ctx") or {})
        return bool(ok), str(detail)
    if op == "event":
        envelope = (payload or {}).get("envelope") or {}
        event = str(envelope.get("event") or "")
        ran = 0
        for fn in ctx._subs.get(event, []):
            try:
                fn(envelope)
                ran += 1
            except Exception as exc:  # noqa: BLE001 — isolated like the kernel bus
                ctx.log("warn", f"event handler for '{event}' crashed: "
                                f"{type(exc).__name__}: {str(exc)[:150]}")
        return True, str(ran)
    return False, f"unknown op {op!r}"


def _main() -> None:
    handshake = json.loads(sys.stdin.readline())
    plugin_name = str(handshake.get("plugin") or "plugin")
    try:
        module = _load_module(str(handshake.get("entry") or "plugin.py"))
    except BaseException as exc:  # noqa: BLE001 — anything at import is fatal
        _out({"op": "load_error",
              "error": f"{type(exc).__name__}: {str(exc)[:400]}"})
        os._exit(3)
    ctx = SandboxCtx(plugin_name, HOSTS, handshake.get("config") or {},
                     handshake.get("secrets") or {},
                     {a["name"]: a["function"]
                      for a in handshake.get("actions") or []})
    # The jail arms AFTER the module import (imports open interpreter
    # files) and BEFORE any plugin code runs (on_load and everything
    # after pass through it).
    _install_audit_hook(PLUGIN_DIR, DATA_DIR, HOSTS)
    _out({"op": "ready", "plugin": plugin_name})
    for line in sys.stdin:
        try:
            req = json.loads(line)
        except ValueError:
            continue
        req_id, op, payload = req.get("id"), str(req.get("op") or ""), \
            req.get("payload") or {}
        try:
            ok, detail = _dispatch(ctx, module, op, payload)
        except PermissionError as exc:
            ok, detail = False, f"refused: {exc}"
        except MemoryError:
            # RLIMIT_AS breach: this address space is compromised — die on
            # the spot instead of answering from broken memory (fail-loud).
            # The parent sees the EOF, sets death_reason and marks the
            # plugin degraded; the kernel itself never feels it.
            os._exit(9)
        except BaseException as exc:  # noqa: BLE001 — reply, never die silently
            ok, detail = False, f"{type(exc).__name__}: {str(exc)[:300]}"
        _out({"id": req_id, "ok": bool(ok), "detail": str(detail)[:2000]})
    os._exit(0)


if __name__ == "__main__":
    _main()
