"""TarelGo AIA — sandbox host: the CHILD side of the plugin subprocess sandbox.

Runs as::

    python -m aia.plugins.sandbox_host <name> <plugin_dir> <entry> <data_dir> <limits_json>

Kernel 1.3.3 (the sandbox wave). A plugin whose manifest declares
`sandbox: true` runs in this process instead of inside the kernel. The
host imports the plugin module, serves JSON-RPC requests (one JSON object
per stdin line) and proxies every world-touching capability back to the
parent kernel over the same stdin/stdout channel:

  parent -> child : load / action / hook / unload / ping     (requests)
  child  -> parent: responses + notifications (log) + requests
                    (secret / config / http / subscribe / emit /
                     approvals / tasks / pride)             (nested calls)

Isolation contract (see SECURITY.md, "Plugin sandbox — optional mode"):

- environment: the child receives NO kernel env vars and loads NO .env;
  secrets travel only through per-key requests validated against the
  plugin's declared list on the PARENT side — key values are never in
  /proc/<pid>/environ and never visible in `ps`;
- limits: RLIMIT_AS (memory) and RLIMIT_CPU (lifetime floor) are applied
  BEFORE the plugin module is imported; the wall-clock deadline and the
  per-call CPU budget are enforced by the parent (kill on breach);
- import block: ``sys.modules["aia"] = None`` makes ``import aia...``
  fail in the child, so a sandboxed plugin reaches the kernel ONLY
  through the proxied ctx — this is accident containment, not a prison:
  a module that loads kernel files directly by path bypasses it, and the
  sandbox is honest about that scope in SECURITY.md;
- fs: the child's working directory is the plugin's private data dir;
  ``ctx.data_path`` resolves inside it, and the parent re-checks the jail
  on its side.

The host imports ONLY the standard library plus the plugin module —
never aia.config, so no .env ever loads here.
"""
import importlib.util
import json
import os
import resource
import sys
import traceback

_SUBSCRIPTIONS: dict = {}
_MODULE = None
_CTX = None


def _send_raw(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    sys.stdout.flush()


def _apply_limits(limits: dict) -> None:
    memory_mb = int(limits.get("memory_mb") or 0)
    cpu_seconds = int(limits.get("cpu_lifetime_sec") or 0)
    if memory_mb > 0:
        ceiling = memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (ceiling, ceiling))
    if cpu_seconds > 0:
        soft = cpu_seconds
        hard = cpu_seconds + 60   # SIGXCPU at soft, SIGKILL headroom at hard
        resource.setrlimit(resource.RLIMIT_CPU, (soft, hard))


def _install_jail(data_dir: str, plugin_dir: str) -> None:
    """The child jail (Python audit hook, installed BEFORE the plugin module
    is imported — it cannot be removed):

    - filesystem: open() is allowed only inside the plugin's data dir, the
      plugin folder itself, the Python runtime (stdlib + site-packages, so
      imports work) and /dev + temp — reading the kernel's .env, another
      plugin's data or /etc/passwd is a loud PermissionDenied;
    - network: socket.connect is refused — a sandboxed plugin reaches the
      network only through ctx.http (declared hosts, parent-side check);
    - processes: fork/exec/system/subprocess and ctypes dlopen are refused.

    Honest scope note for SECURITY.md: the jail bounds ACCIDENTS and gives
    real secret/network/fs hygiene; a determined attacker with arbitrary
    code execution can still read kernel files by raw syscall — the whole
    ecosystem rule stands: install only plugins you trust.
    """
    import site
    import tempfile
    allowed = [os.path.realpath(data_dir) + os.sep,
               os.path.realpath(plugin_dir) + os.sep,
               tempfile.gettempdir() + os.sep,
               "/dev/", "/proc/self/"]
    for root in [sys.prefix, sys.exec_prefix, sys.base_prefix]:
        allowed.append(os.path.realpath(root) + os.sep)
    try:
        for root in site.getsitepackages():
            allowed.append(os.path.realpath(root) + os.sep)
        allowed.append(os.path.realpath(site.getusersitepackages()) + os.sep)
    except Exception:  # noqa: BLE001 — site config trouble keeps the core jail
        pass

    def _jailed_path(path) -> str:
        abs_path = os.path.realpath(os.path.abspath(os.fspath(path)))
        for prefix in allowed:
            if abs_path.startswith(prefix):
                return abs_path
        raise PermissionError(
            f"sandbox jail: open({path!r}) refused — allowed roots: "
            f"plugin data dir, plugin folder, python runtime, temp")

    def _hook(event: str, args) -> None:
        if event == "open":
            path = args[0]
            if path is None:
                return
            try:
                _jailed_path(path)
            except (TypeError, ValueError):
                return
        elif event in ("socket.connect", "socket.bind", "socket.listen"):
            raise PermissionError("sandbox jail: sockets are refused — use "
                                  "ctx.http (declared hosts, parent-side check)")
        elif event in ("os.fork", "os.forkpty", "os.system", "os.exec",
                       "os.posix_spawn", "subprocess.Popen",
                       "ctypes.dlopen", "ctypes.dlsym"):
            raise PermissionError(f"sandbox jail: {event} is refused")

    sys.addaudithook(_hook)


class _SandboxCtx:
    """The proxied PluginContext: every world-touching call becomes an IPC
    request. The parent owns the permissions, the secrets and the network;
    this side never trusts itself with a decision."""

    def __init__(self, plugin_name: str, permissions: dict,
                 declared_events: list, data_dir: str):
        self.plugin_name = plugin_name
        self.permissions = permissions or {}
        self.declared_events = list(declared_events or [])
        self._data_dir = data_dir
        self._req_seq = 0

    # ------------------------------------------------------------ transport
    def _send(self, obj: dict) -> None:
        _send_raw(obj)

    def _call_parent(self, method: str, params: dict):
        self._req_seq += 1
        req_id = f"c{self._req_seq}"
        self._send({"req_id": req_id, "method": method, "params": params})
        return _wait_parent_reply(req_id)

    # ----------------------------------------------------------------- log
    def log(self, level: str, message: str) -> None:
        self._send({"notify": "log", "level": level,
                    "message": str(message)[:400]})

    # ----------------------------------------------------------------- fs
    def data_path(self, rel: str = ""):
        import pathlib
        if not self.permissions.get("fs"):
            raise PermissionDenied(
                f"plugin '{self.plugin_name}' has no fs permission")
        base = pathlib.Path(self._data_dir).resolve()
        base.mkdir(parents=True, exist_ok=True)
        if not rel:
            return base
        candidate = (base / str(rel)).resolve()
        if base not in candidate.parents and candidate != base:
            raise PermissionDenied(f"path {rel!r} escapes the plugin data dir")
        return candidate

    # ------------------------------------------------------------ secrets
    def secret(self, key: str) -> str:
        if key not in (self.permissions.get("secrets") or []):
            raise PermissionDenied(
                f"secret '{key}' is not declared in plugin.yaml of "
                f"'{self.plugin_name}'")
        out = self._call_parent("secret", {"key": key})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "secret refused"))
        return out.get("value") or ""

    # ------------------------------------------------------------- config
    def config(self, key: str) -> str:
        out = self._call_parent("config", {"key": key})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "config refused"))
        return out.get("value") or ""

    # -------------------------------------------------------------- http
    def http(self, method: str, url: str, *, headers=None, body=None,
             timeout: float = 20.0) -> dict:
        out = self._call_parent("http", {"method": method, "url": url,
                                         "headers": headers or {},
                                         "body": body,
                                         "timeout": timeout})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "http refused"))
        return out.get("value") or {}

    # ------------------------------------------- event bus + approvals (2.0)
    def on_event(self, event: str, fn) -> bool:
        if event not in self.declared_events:
            raise PermissionDenied(
                f"event '{event}' is not declared in the manifest of "
                f"plugin '{self.plugin_name}' (declared: {self.declared_events})")
        out = self._call_parent("subscribe", {"event": event})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "subscribe refused"))
        _SUBSCRIPTIONS[event] = fn
        return bool(out.get("value", True))

    def event_emit(self, event: str, data=None) -> int:
        out = self._call_parent("emit", {"event": event,
                                         "data": data if data is None else dict(data)})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "emit refused"))
        return int(out.get("value") or 0)

    def approval_request(self, prompt: str, ttl_hours=None) -> int:
        out = self._call_parent("approval_request",
                                {"prompt": prompt, "ttl_hours": ttl_hours})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "approval refused"))
        return int(out.get("value") or 0)

    def approval_result(self, approval_id) -> str:
        out = self._call_parent("approval_result", {"approval_id": approval_id})
        if not out.get("ok"):
            return "missing"
        return out.get("value") or "missing"

    # ------------------------------------------------- approvals transport
    def approvals_pending(self) -> list:
        out = self._call_parent("approvals_pending", {})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "refused"))
        return out.get("value") or []

    def approval_resolve(self, approval_id, approved: bool,
                         by: str = "") -> tuple:
        out = self._call_parent("approval_resolve",
                                {"approval_id": approval_id,
                                 "approved": bool(approved), "by": by})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "refused"))
        value = out.get("value") or [False, "refused"]
        return bool(value[0]), str(value[1]) if len(value) > 1 else ""

    # ------------------------------------------------- tasks + pride (1.3)
    def tasks_submit(self, agent_id, name: str, tree: dict,
                     priority: int = 0) -> tuple:
        out = self._call_parent("tasks_submit",
                                {"agent_id": agent_id, "name": name,
                                 "tree": tree, "priority": priority})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "refused"))
        value = out.get("value") or [False, "refused"]
        return bool(value[0]), str(value[1]) if len(value) > 1 else ""

    def tasks_status(self, task_id, limit: int = 5) -> dict:
        out = self._call_parent("tasks_status",
                                {"task_id": task_id, "limit": limit})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "refused"))
        return out.get("value") or {"ok": False, "error": "refused"}

    def pride_list(self) -> list:
        out = self._call_parent("pride_list", {})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "refused"))
        return out.get("value") or []

    def pride_control(self, action: str, squad: str = "",
                      by: str = "") -> dict:
        out = self._call_parent("pride_control",
                                {"action": action, "squad": squad, "by": by})
        if not out.get("ok"):
            raise PermissionDenied(str(out.get("error") or "refused"))
        return out.get("value") or {}


class PermissionDenied(PermissionError):
    pass


def _wait_parent_reply(req_id: str):
    """Read stdin until the reply to OUR request arrives, serving parent
    requests (hook pushes) on the way. The parent is the clock authority:
    if the pipe dies the child exits."""
    while True:
        line = sys.stdin.readline()
        if not line:
            raise SystemExit(0)   # parent closed the pipe — nothing to serve
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if msg.get("reply_to") == req_id:
            return msg
        if "id" in msg:
            _serve_parent_request(msg)


def _serve_parent_request(req: dict) -> None:
    """One parent request: action / hook / ping / unload. Every answer is
    a JSON line; a crashing handler answers ok=false, never a crash."""
    method = str(req.get("method") or "")
    params = req.get("params") or {}
    out: dict = {"id": req.get("id"), "ok": True, "result": None}
    try:
        if method == "ping":
            out["result"] = {"pong": True, "plugin": _MODULE and getattr(_MODULE, "__name__", "")}
        elif method == "hook":
            out["result"] = _run_hook(params)
        elif method == "action":
            out["result"] = _run_action(params)
        elif method == "unload":
            out["result"] = _run_unload()
        elif method == "load":
            out["result"] = _run_load(params)
        else:
            out["ok"] = False
            out["error"] = f"unknown method {method!r}"
    except Exception as exc:  # noqa: BLE001 — the host never dies on a request
        out["ok"] = False
        out["error"] = f"{type(exc).__name__}: {exc}"
    _send_raw(out)


def _run_hook(params: dict):
    """Parent-pushed delivery: kernel hooks (args list, ctx replaced by the
    child's proxied ctx) and bus events (name=on_event). The sandboxed
    plugin's return value travels back JSON-serialized (hooks may return
    verdict dicts)."""
    name = str(params.get("name") or "")
    if name == "on_event":
        event = str(params.get("event") or "")
        fn = _SUBSCRIPTIONS.get(event)
        if fn is None:
            return {"handled": False}
        envelope = params.get("data") or {}
        fn(envelope)
        return {"handled": True}
    fn = getattr(_MODULE, name, None) if _MODULE else None
    if not callable(fn):
        return {"handled": False}
    args = []
    for a in params.get("args") or []:
        if isinstance(a, dict) and a.get("__ctx__"):
            args.append(_CTX)
        else:
            args.append(a)
    if not args and "payload" in params:
        args = [params.get("payload")]
    value = fn(*args)
    return {"handled": True, "value": value}


def _run_action(params: dict):
    name = str(params.get("function") or "")
    fn = getattr(_MODULE, name, None) if _MODULE else None
    if not callable(fn):
        return {"ok": False, "error": f"function {name}() not found"}
    ok, detail = fn(params.get("params") or {}, params.get("run_ctx") or {})
    return {"ok": bool(ok), "detail": detail}


def _run_load(params: dict):
    """Import the plugin module and run on_load. Permissions/events/data
    dir travel in params (the parent parsed the manifest)."""
    global _MODULE, _CTX
    permissions = params.get("permissions") or {}
    _CTX = _SandboxCtx(str(params.get("name") or "plugin"), permissions,
                       params.get("events") or [], str(params.get("data_dir") or "."))
    plugin_dir = str(params.get("plugin_dir") or ".")
    entry = str(params.get("entry") or "plugin.py")
    path = os.path.join(plugin_dir, entry)
    spec = importlib.util.spec_from_file_location(
        f"sandbox_plugin_{str(params.get('name') or 'x').replace('-', '_')}", path)
    if spec is None or spec.loader is None:
        return {"ok": False, "error": f"cannot import {path}"}
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    _MODULE = module
    err = ""
    fn = getattr(module, "on_load", None)
    if callable(fn):
        try:
            fn(_CTX)
        except Exception as exc:  # noqa: BLE001
            err = f"on_load crashed: {type(exc).__name__}: {exc}"
    return {"ok": not err, "error": err,
            "has_on_load": callable(fn)}


def _run_unload():
    err = ""
    fn = getattr(_MODULE, "on_unload", None) if _MODULE else None
    if callable(fn):
        try:
            fn(_CTX)
        except Exception as exc:  # noqa: BLE001
            err = f"on_unload crashed: {type(exc).__name__}: {exc}"
    return {"ok": not err, "error": err}


def main() -> None:
    args = sys.argv[1:]
    if len(args) < 5:
        sys.stderr.write("usage: sandbox_host <name> <plugin_dir> <entry> "
                         "<data_dir> <limits_json>\n")
        raise SystemExit(2)
    name, plugin_dir, entry, data_dir = args[0], args[1], args[2], args[3]
    try:
        limits = json.loads(args[4] or "{}")
    except ValueError:
        limits = {}
    try:
        _apply_limits(limits)
    except (ValueError, OSError) as exc:
        sys.stderr.write(f"limits refused: {exc}\n")
        raise SystemExit(3)
    os.chdir(data_dir if os.path.isdir(data_dir) else ".")
    # The import block: `import aia...` can never resolve in the child.
    sys.modules["aia"] = None
    sys.path.insert(0, plugin_dir)
    _install_jail(data_dir, plugin_dir)
    sys.stderr.write(f"sandbox-host ready: {name}\n")
    sys.stderr.flush()
    _READY = {"name": name, "plugin_dir": plugin_dir, "entry": entry,
              "data_dir": data_dir, "limits": limits}
    while True:
        line = sys.stdin.readline()
        if not line:
            break   # parent gone — exit quietly (the kernel survives anyway)
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if not isinstance(req, dict) or "id" not in req:
            continue
        if req.get("method") == "shutdown":
            _run_unload()
            break
        # `load` carries the ctx parameters; other methods need no setup.
        if req.get("method") == "load":
            req.setdefault("params", {})
            req["params"].update(_READY)
        try:
            _serve_parent_request(req)
        except SystemExit:
            raise
        except Exception:  # noqa: BLE001 — answered by _serve_parent_request already
            traceback.print_exc(file=sys.stderr)


if __name__ == "__main__":
    main()
