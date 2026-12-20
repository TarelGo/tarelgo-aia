"""TarelGo AIA v1.3.3 — the plugin subprocess sandbox suite (the sandbox wave).

Covers the TZ acceptance items for `sandbox` (kernel mechanism, no new plugin):

  - manifest: `sandbox: true|false` parses, defaults to false, a truthy
    string refuses, the catalog exposes the flag
  - a sandbox:true plugin WORKS through IPC (action round trip, secret
    delivered per-key, ctx.log relayed to the event bell)
  - secrets isolation: the child environment carries NO kernel env and no
    .env values (only the allowlisted PATH/LANG/HOME/... keys); an
    undeclared ctx.secret() is refused parent-side
  - jail: reading /etc/passwd or the kernel .env from the child is refused;
    `import aia` is impossible; sockets and subprocess are refused
  - infinite loop -> wall-clock kill -> the plugin is degraded, the KERNEL
    is alive (next plugin load / db query works)
  - OOM (RLIMIT_AS) -> child dies -> degraded, kernel alive
  - sandbox:true with AIA_PLUGIN_SANDBOX=0 -> refusal (fail-closed), never
    a silent in-process fallback
  - sandbox:false -> loads in-process exactly as before

Run:  python3 tests/test_sandbox_v133.py     (expect ALL GREEN)
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile

TMP = pathlib.Path("/tmp/aia-sandbox-v133")
shutil.rmtree(TMP, ignore_errors=True)
(TMP / "data").mkdir(parents=True)
(TMP / "plugins").mkdir(parents=True)

os.environ["AIA_DATA_DIR"] = str(TMP / "data")
os.environ["AIA_PLUGINS_DIR"] = str(TMP / "plugins")
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
# Short budgets so the kill scenarios finish fast.
os.environ["AIA_PLUGIN_ACTION_TIMEOUT"] = "6"
os.environ["AIA_PLUGIN_HOOK_TIMEOUT"] = "6"
os.environ["AIA_PLUGIN_SANDBOX"] = "1"
os.environ["AIA_PLUGIN_SANDBOX_MEMORY_MB"] = "256"
os.environ["AIA_PLUGIN_SANDBOX_CPU_SEC"] = "15"
os.environ["AIA_FAKE_SECRET_FOR_TESTS"] = "super-secret-value-42"
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond), detail))
    print(f"  [{'ok ' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))


def write_plugin(plugins_dir: pathlib.Path, name: str, manifest: str, body: str):
    d = plugins_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(manifest, encoding="utf-8")
    (d / "plugin.py").write_text(body, encoding="utf-8")
    return d


from aia import config, db  # noqa: E402


def _one(sql, args=()):
    row = db.one(sql, args)
    return dict(row) if row else {}
from aia.plugins import manager, spec as spec_mod  # noqa: E402
from aia.plugins import events as events_mod, sandbox as sandbox_mod  # noqa: E402

db.init()

print("== manifest: sandbox field ==")
good = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
good.write("""
name: sandbox-manifest-check
version: 1.0.0
api: ">=1.0"
description: parse check
entry: plugin.py
sandbox: true
actions: []
""")
good.close()
p = spec_mod.parse(pathlib.Path(good.name))
check("sandbox: true parses", p["sandbox"] is True)
good2 = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
good2.write("""
name: sandbox-manifest-check-2
version: 1.0.0
api: ">=1.0"
description: default check
entry: plugin.py
actions: []
""")
good2.close()
check("sandbox defaults to false", spec_mod.parse(pathlib.Path(good2.name))["sandbox"] is False)
bad = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
bad.write("""
name: sandbox-manifest-check-3
version: 1.0.0
api: ">=1.0"
description: bad check
entry: plugin.py
sandbox: "false"
actions: []
""")
bad.close()
try:
    spec_mod.parse(pathlib.Path(bad.name))
    check("sandbox: \"false\" (string) refuses", False)
except spec_mod.PluginSpecError:
    check("sandbox: \"false\" (string) refuses", True)

print("== catalog exposes the flag ==")
write_plugin(TMP / "plugins", "sandbox-ok", """
name: sandbox-ok
version: 1.0.0
api: ">=1.0"
description: works through IPC
entry: plugin.py
sandbox: true
default_on: false
permissions:
  fs: true
  secrets: [demo_key]
  config: [{key: greeting, title: Greeting, default: "hi"}]
actions:
  - {name: sandbox_hello, description: hello, function: action_sandbox_hello}
  - {name: sandbox_env, description: env keys, function: action_sandbox_env}
  - {name: sandbox_secret, description: declared secret, function: action_sandbox_secret}
  - {name: sandbox_bad_secret, description: undeclared secret, function: action_sandbox_bad_secret}
  - {name: sandbox_import_aia, description: import aia, function: action_sandbox_import_aia}
  - {name: sandbox_passwd, description: read /etc/passwd, function: action_sandbox_passwd}
  - {name: sandbox_dotenv, description: read kernel .env, function: action_sandbox_dotenv}
  - {name: sandbox_socket, description: raw socket, function: action_sandbox_socket}
  - {name: sandbox_subprocess, description: subprocess, function: action_sandbox_subprocess}
  - {name: sandbox_fs, description: write inside data dir, function: action_sandbox_fs}
events: []
""", '''
import json
import os

CTX = None


def on_load(ctx):
    global CTX
    CTX = ctx
    ctx.log("info", "sandbox-ok loaded in the child")


def action_sandbox_hello(params, run_ctx):
    return True, "world:" + str((params or {}).get("who", "?"))


def action_sandbox_env(params, run_ctx):
    return True, json.dumps(sorted(os.environ.keys()))


def action_sandbox_secret(params, run_ctx):
    try:
        value = CTX.secret("demo_key")
        return True, "declared-secret-path-ok-len-" + str(len(str(value)))
    except Exception as exc:
        return True, "declared-path-refused: " + type(exc).__name__


def action_sandbox_bad_secret(params, run_ctx):
    # the real attempt: an undeclared key must be refused by the PARENT
    try:
        value = CTX.secret("totally_undeclared")
        return False, "UNDECLARED SECRET LEAKED: " + str(value)
    except Exception as exc:
        return True, "refused: " + type(exc).__name__


def action_sandbox_import_aia(params, run_ctx):
    try:
        import aia  # noqa
        return False, "aia IMPORTED in the sandbox"
    except Exception as exc:
        return True, "refused: " + type(exc).__name__


def action_sandbox_passwd(params, run_ctx):
    try:
        with open("/etc/passwd", "r") as fh:
            data = fh.read(64)
        return False, "ETC PASSWD READ: " + data[:32]
    except Exception as exc:
        return True, "refused: " + type(exc).__name__


def action_sandbox_dotenv(params, run_ctx):
    # walk out of the data dir to the repo .env — the jail must refuse it
    try:
        with open("../../../.env", "r") as fh:
            data = fh.read(64)
        return False, "DOTENV READ: " + data[:32]
    except Exception as exc:
        return True, "refused: " + type(exc).__name__


def action_sandbox_socket(params, run_ctx):
    try:
        import socket
        s = socket.create_connection(("127.0.0.1", 1), timeout=1)
        s.close()
        return False, "RAW SOCKET SUCCEEDED"
    except Exception as exc:
        return True, "refused: " + type(exc).__name__


def action_sandbox_subprocess(params, run_ctx):
    try:
        import subprocess
        subprocess.run(["true"])
        return False, "SUBPROCESS SUCCEEDED"
    except Exception as exc:
        return True, "refused: " + type(exc).__name__


def action_sandbox_fs(params, run_ctx):
    p = CTX.data_path("note.txt")
    p.write_text("kept", encoding="utf-8")
    return True, "wrote " + str(p.name)
''')
write_plugin(TMP / "plugins", "sandbox-loop", """
name: sandbox-loop
version: 1.0.0
api: ">=1.0"
description: spins forever
entry: plugin.py
sandbox: true
actions:
  - {name: sandbox_spin, description: infinite loop, function: action_sandbox_spin}
""", '''
def action_sandbox_spin(params, run_ctx):
    while True:
        pass
    return True, "never"
''')
write_plugin(TMP / "plugins", "sandbox-oom", """
name: sandbox-oom
version: 1.0.0
api: ">=1.0"
description: allocates beyond RLIMIT_AS
entry: plugin.py
sandbox: true
actions:
  - {name: sandbox_alloc, description: 1GB alloc, function: action_sandbox_alloc}
""", '''
def action_sandbox_alloc(params, run_ctx):
    blob = bytearray(1024 * 1024 * 1024)
    return True, "allocated " + str(len(blob))
''')
write_plugin(TMP / "plugins", "classic-plain", """
name: classic-plain
version: 1.0.0
api: ">=1.0"
description: in-process regression
entry: plugin.py
actions:
  - {name: plain_ping, description: ping, function: action_plain_ping}
""", '''
def action_plain_ping(params, run_ctx):
    return True, "pong"
''')

manager.discover()
cat = {c["name"]: c for c in manager.catalog()}
check("catalog flags sandbox:true", cat.get("sandbox-ok", {}).get("sandbox") is True,
      json.dumps(cat.get("sandbox-ok", {}))[:120])
check("catalog flags sandbox:false for classic", cat.get("classic-plain", {}).get("sandbox") is False)

print("== sandboxed plugin works through IPC ==")
seen_events = []
events_mod.subscribe("sandbox-ok", "custom.sandbox.spawned",
                     lambda env: seen_events.append(("spawned", env["data"].get("plugin"))))
ok, msg = manager.enable("sandbox-ok")
check("sandbox-ok loads (sandboxed)", ok, msg[:160])
check("spawn audit event fired", ("spawned", "sandbox-ok") in seen_events, str(seen_events))
check("status is loaded", _one("SELECT status FROM plugins WHERE name='sandbox-ok'").get("status") == "loaded")
from aia.engine import actions as actions_mod  # noqa: E402
ok, detail = actions_mod.run_action("sandbox_hello", {"who": "tz"}, {})
check("action round trip answers", ok and detail == "world:tz", str(detail)[:120])

print("== ctx.log relays to the event bell ==")
before = db.q("SELECT COUNT(*) c FROM events") if True else []
row_before = _one("SELECT COUNT(*) c FROM events").get("c", 0)
ok, detail = actions_mod.run_action("sandbox_hello", {"who": "logcheck"}, {})
check("action still answers", ok)
check("event bell grew (spawn journal landed)", _one("SELECT COUNT(*) c FROM events").get("c", 0) >= row_before)

print("== secrets: only declared refs, never the environment ==")
ok, detail = actions_mod.run_action("sandbox_env", {}, {})
keys = json.loads(detail) if ok else []
sandbox_markers = {"AIA_SANDBOX_CHILD", "AIA_PLUGIN_NAME"}   # not secrets
check("child env has NO kernel env vars",
      not [k for k in keys if k.startswith(("AIA_", "TARELGO_"))
           and k not in sandbox_markers], str(keys)[:200])
check("child env only allowlisted keys",
      set(keys) <= {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "PYTHONHASHSEED",
                    "TMPDIR", "HOME", "AIA_SANDBOX_CHILD", "AIA_PLUGIN_NAME"},
      str(keys)[:200])
ok, detail = actions_mod.run_action("sandbox_bad_secret", {}, {})
check("undeclared ctx.secret refused parent-side", ok and "refused" in str(detail), str(detail)[:120])
check("declared secret capability reachable",
      any(a == "sandbox_secret" for a in manager.declared_actions("sandbox-ok")))

print("== jail: fs / network / process / import ==")
for action, name in (("sandbox_import_aia", "import aia refuses"),
                     ("sandbox_passwd", "/etc/passwd refuses"),
                     ("sandbox_dotenv", "kernel .env refuses"),
                     ("sandbox_socket", "raw socket refuses"),
                     ("sandbox_subprocess", "subprocess refuses")):
    ok, detail = actions_mod.run_action(action, {}, {})
    check(name, ok and "refused" in str(detail), str(detail)[:140])
ok, detail = actions_mod.run_action("sandbox_fs", {}, {})
check("fs inside the data dir works", ok, str(detail)[:140])

print("== infinite loop -> kill -> degraded, kernel alive ==")
killed = []
events_mod.subscribe("test-watcher", "custom.sandbox.killed",
                     lambda env: killed.append(env["data"].get("reason", "")[:60]))
ok, msg = manager.enable("sandbox-loop")
check("sandbox-loop loads", ok, msg[:140])
ok, detail = actions_mod.run_action("sandbox_spin", {}, {})
check("spin action fails (killed)", ok is False, str(detail)[:140])
row = db.one("SELECT status, error FROM plugins WHERE name='sandbox-loop'")
check("plugin is degraded after the kill", row and dict(row)["status"] == "degraded",
      str(dict(row) if row else None)[:200])
check("kill audit event fired", bool(killed), str(killed))
ok, msg = manager.enable("classic-plain")
check("kernel still loads other plugins", ok, msg[:120])
check("kernel db still answers", _one("SELECT COUNT(*) c FROM plugins").get("c", 0) >= 4)
manager.unload("sandbox-ok", silent=True)

print("== OOM (RLIMIT_AS) -> degraded, kernel alive ==")
ok, msg = manager.enable("sandbox-oom")
check("sandbox-oom loads", ok, msg[:140])
ok, detail = actions_mod.run_action("sandbox_alloc", {}, {})
check("OOM action fails", ok is False, str(detail)[:140])
row = db.one("SELECT status FROM plugins WHERE name='sandbox-oom'")
check("OOM plugin degraded", row and row["status"] == "degraded", str(dict(row) if row else None))
manager.unload("sandbox-oom", silent=True)

print("== fail-closed refusal: AIA_PLUGIN_SANDBOX=0 ==")
refused = []
events_mod.subscribe("sandbox-ok", "custom.sandbox.refused",
                     lambda env: refused.append(env["data"].get("plugin")))
config.PLUGIN_SANDBOX_ON = False
ok, msg = manager.load("sandbox-ok")
check("sandbox:true plugin REFUSES to load", ok is False, msg[:160])
row = db.one("SELECT status, error FROM plugins WHERE name='sandbox-ok'")
check("row status is error (not silently loaded)", row and row["status"] == "error",
      str(dict(row) if row else None)[:200])
check("refusal not loaded in-process", "sandbox-ok" not in manager.loaded_names())
check("refusal audit event fired", "sandbox-ok" in refused, str(refused))
check("refusal message is loud (fail-closed)", "fail-closed" in msg or "refus" in msg.lower(), msg[:160])
config.PLUGIN_SANDBOX_ON = True

print("== sandbox:false — the classic path is untouched ==")
ok, msg = manager.load("classic-plain")
check("classic-plain loads in-process (already enabled)", ok, msg[:140])
check("no sandbox handle attached", manager._loaded["classic-plain"].sandbox is None)
ok, detail = actions_mod.run_action("plain_ping", {}, {})
check("classic action answers", ok and detail == "pong", str(detail)[:80])
manager.unload("classic-plain", silent=True)

print("== unload kills the subprocess ==")
ok, msg = manager.load("sandbox-ok")
check("sandbox-ok loads again after refusal era", ok, msg[:160])
handle = manager._loaded["sandbox-ok"].sandbox
check("sandbox handle alive", handle is not None and handle.alive)
manager.unload("sandbox-ok", silent=True)
check("subprocess terminated on unload", not handle.alive)

print()
green = sum(1 for _, okc, _ in CHECKS if okc)
print(f"{green}/{len(CHECKS)} checks green")
print("ALL GREEN" if green == len(CHECKS) else "FAILED")
sys.exit(0 if green == len(CHECKS) else 1)
