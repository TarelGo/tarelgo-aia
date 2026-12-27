"""TarelGo AIA v1.3.3 — unit suite: the plugin sandbox (Plugin API 2.3).

Fronts, one suite:

  - spec — `sandbox: true` parses; sandbox + hook-chain hooks REFUSES
    (the chain runs in-process by design); sandbox + permissions.tasks
    refuses; pre-2.3 manifests load unchanged (sandbox defaults false).
  - launch — the plugin runs in a SEPARATE python child (isolated mode):
    on_load through the IPC pipe, actions answered through the pipe, the
    kernel alive the whole time.
  - secrets — the child receives ONLY its declared secrets (via the
    stdin handshake): a canary in the PARENT env is invisible to the
    child's os.environ, an undeclared ctx.secret() key refuses, and the
    declared one works. Nothing secret rides env or argv.
  - fs jail — writing inside ctx.data_path() works; opening /etc/passwd
    refuses (PEP 578 audit hook); `import aia` refuses (the kernel is
    unreachable by design).
  - network — ctx.http() to a host outside permissions.network refuses.
  - events — a bus event the manifest declares reaches the child handler
    (kernel emit -> bounded pump -> IPC -> child appends to its data dir).
  - oom — a 2 GB bytearray under the 256 MB RLIMIT_AS answers False with
    MemoryError and the child SURVIVES (kernel untouched, echo still ok).
  - die-hard — a plugin SIGKILLing its own child: the action fails with
    the death reason, the plugin DEGRADES, the kernel stays alive, the
    sandbox kill lands in the event bell (audit).
  - wall clock — an infinite loop inside an action: the watchdog SIGKILLs
    the process group within the action timeout, plugin degrades, kernel
    alive.
  - fail-loud — AIA_SANDBOX=0: a sandbox: true plugin REFUSES to load
    (no quiet in-process fallback), verified in a subprocess.
  - in-process — a sandbox: false plugin loads exactly as before.

Run:  python3 tests/test_sandbox.py     (expect ALL GREEN)
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path("/tmp/aia-sbx-unit")
PLUGINS = TMP / "plugins"
DATA = TMP / "data"

os.environ["AIA_DATA_DIR"] = str(DATA)
os.environ["AIA_PLUGINS_DIR"] = str(PLUGINS)
os.environ["AIA_ADMIN_PATH"] = "panel-sbx-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "1"
os.environ["AIA_PLUGIN_ACTION_TIMEOUT"] = "3"   # wall-clock fuse (fast tests)
os.environ["AIA_PLUGIN_HOOK_TIMEOUT"] = "10"
os.environ["AIA_SBX_CANARY"] = "super-secret-canary-value"   # parent env only

shutil.rmtree(TMP, ignore_errors=True)
PLUGINS.mkdir(parents=True, exist_ok=True)

sys.path.insert(0, str(ROOT))

FAILED: list[str] = []


def check(name: str, cond, detail: str = "") -> bool:
    ok = bool(cond)
    if not ok:
        FAILED.append(f"{name} — {detail}")
    print(f"  [{'ok ' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    return ok


# --------------------------------------------------------------- manifests
SBX = PLUGINS / "sbx-test"
SBX.mkdir(parents=True)
(SBX / "plugin.yaml").write_text("""\
name: sbx-test
version: 1.0.0
api: ">=2.0"
description: sandbox unit-test plugin (runs out-of-process)
entry: plugin.py
sandbox: true
permissions:
  network: []
  secrets: [demo_key]
  fs: true
  config:
    - {key: greeting, title: "Greeting", default: "hello"}
actions:
  - {name: sbx_echo, description: "echo + env keys", function: action_sbx_echo}
  - {name: sbx_secret, description: "read declared secret", function: action_sbx_secret}
  - {name: sbx_secret_bad, description: "read undeclared secret", function: action_sbx_secret_bad}
  - {name: sbx_write, description: "write into the data jail", function: action_sbx_write}
  - {name: sbx_etc, description: "read /etc/passwd (must refuse)", function: action_sbx_etc}
  - {name: sbx_aia, description: "import aia (must refuse)", function: action_sbx_aia}
  - {name: sbx_net, description: "http to undeclared host (must refuse)", function: action_sbx_net}
  - {name: sbx_oom, description: "allocate 2GB (rlimit)", function: action_sbx_oom}
  - {name: sbx_die, description: "SIGKILL own child", function: action_sbx_die}
  - {name: sbx_spin, description: "infinite loop (wall clock)", function: action_sbx_spin}
events:
  - llm.call.finished
""", encoding="utf-8")
(SBX / "plugin.py").write_text("""\
import json
import os
import signal

CTX = None


def on_load(ctx):
    global CTX
    CTX = ctx
    ctx.log("info", "sbx-test loaded in the sandbox child")
    ctx.on_event("llm.call.finished", _on_llm)


def _on_llm(envelope):
    try:
        path = CTX.data_path("events.jsonl")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(envelope.get("data") or {}) + "\\n")
    except Exception:
        pass


def action_sbx_echo(params, run_ctx):
    return True, json.dumps({"echo": params.get("text", ""),
                             "config": CTX.config("greeting"),
                             "env_keys": sorted(os.environ)})


def action_sbx_secret(params, run_ctx):
    value = CTX.secret("demo_key")
    return True, json.dumps({"prefix": value[:4], "len": len(value)})


def action_sbx_secret_bad(params, run_ctx):
    CTX.secret("undeclared_key")
    return True, "should not get here"


def action_sbx_write(params, run_ctx):
    path = CTX.data_path("out.txt")
    path.write_text("ok", encoding="utf-8")
    return True, str(path)


def action_sbx_etc(params, run_ctx):
    with open("/etc/passwd", "r", encoding="utf-8") as fh:
        return True, fh.read(50)


def action_sbx_aia(params, run_ctx):
    import aia
    return True, "kernel imported"


def action_sbx_net(params, run_ctx):
    CTX.http("GET", "https://evil.example.com/x")
    return True, "should not get here"


def action_sbx_oom(params, run_ctx):
    blob = bytearray(2 * 1024 * 1024 * 1024)   # 2 GB vs 256 MB RLIMIT_AS
    return True, str(len(blob))


def action_sbx_die(params, run_ctx):
    os.kill(os.getpid(), signal.SIGKILL)
    return True, "should not get here"


def action_sbx_spin(params, run_ctx):
    while True:
        pass
""", encoding="utf-8")

NORMAL = PLUGINS / "sbx-normal"
NORMAL.mkdir(parents=True)
(NORMAL / "plugin.yaml").write_text("""\
name: sbx-normal
version: 1.0.0
api: ">=1.0"
description: in-process control plugin (no sandbox flag)
entry: plugin.py
permissions: {}
actions:
  - {name: normal_ping, description: "ping", function: action_normal_ping}
""", encoding="utf-8")
(NORMAL / "plugin.py").write_text("""\
def action_normal_ping(params, run_ctx):
    return True, "pong"
""", encoding="utf-8")

from aia import config, crypto, db            # noqa: E402
from aia.engine import actions as actions_mod  # noqa: E402
from aia.plugins import manager as mgr  # noqa: E402  (the singleton itself)
from aia.plugins import sandbox as sandbox_mod, spec as spec_mod  # noqa: E402

db.init()
import unittest.mock  # noqa: E402

# The unit instance has no Fernet secret yet: crypto.encrypt is a no-op
# stand-in, crypto.decrypt must mirror it for the handshake snapshot.
unittest.mock.patch.object(crypto, "encrypt", lambda text: text).start()
unittest.mock.patch.object(crypto, "decrypt", lambda token: token or "").start()
db.kv_set("plugin_secret:sbx-test:demo_key", "dem0-SecretValue-1234")

print("== sandbox spec")
m = SBX / "plugin.yaml"
parsed = spec_mod.parse(m)
check("sandbox: true parsed", parsed.get("sandbox") is True)
check("in-process default false",
      spec_mod.parse(NORMAL / "plugin.yaml").get("sandbox") is False)
bad = SBX / "plugin.yaml"
original = bad.read_text(encoding="utf-8")
bad.write_text(original.replace("entry: plugin.py",
                                "entry: plugin.py\nhooks: [before_llm_call]"),
               encoding="utf-8")
try:
    spec_mod.parse(bad)
    check("sandbox + hooks refuses", False, "no error raised")
except spec_mod.PluginSpecError as exc:
    check("sandbox + hooks refuses", "cannot declare hooks" in str(exc))
bad.write_text(original, encoding="utf-8")

print("== sandbox launch + IPC")
disc = mgr.discover()
check("discover ok", any(d["name"] == "sbx-test" and d["ok"] for d in disc))
ok, msg = mgr.enable("sbx-test")
check("enable sbx-test", ok, msg)
ok, msg = mgr.enable("sbx-normal")
check("enable sbx-normal", ok, msg)
check("sbx-test loaded", mgr.is_loaded("sbx-test"))
check("host attached", mgr._loaded["sbx-test"].host is not None)
check("child process alive", mgr._loaded["sbx-test"].host.alive)
check("separate interpreter",
      mgr._loaded["sbx-test"].host.proc is not None
      and mgr._loaded["sbx-test"].host.proc.pid != os.getpid())

ok, detail = actions_mod.run_action("sbx_echo", {"text": "hi"}, {"vars": {}})
check("action through IPC", ok, detail)
body = json.loads(detail) if ok else {}
check("params delivered", body.get("echo") == "hi", str(body))
check("config snapshot delivered", body.get("config") == "hello", str(body))
env_keys = body.get("env_keys") or []
check("child env is clean", env_keys in ([], ["PATH", "LANG"]) or
      all(k in ("PATH", "LANG") for k in env_keys), str(env_keys))
check("parent canary NOT in child env",
      "AIA_SBX_CANARY" not in env_keys, str(env_keys))

print("== secrets isolation")
ok, detail = actions_mod.run_action("sbx_secret", {}, {"vars": {}})
check("declared secret readable", ok and json.loads(detail)["prefix"] == "dem0", detail)
ok, detail = actions_mod.run_action("sbx_secret_bad", {}, {"vars": {}})
check("undeclared secret refuses",
      not ok and "not declared" in detail, detail)

print("== fs jail + kernel isolation")
ok, detail = actions_mod.run_action("sbx_write", {}, {"vars": {}})
check("data dir write ok", ok and (DATA / "plugins" / "sbx-test" / "out.txt").exists(), detail)
ok, detail = actions_mod.run_action("sbx_etc", {}, {"vars": {}})
check("/etc/passwd refused", not ok and "outside the jail" in detail, detail)
ok, detail = actions_mod.run_action("sbx_aia", {}, {"vars": {}})
check("import aia refused", not ok and "import 'aia'" in detail, detail)

print("== network allowlist")
ok, detail = actions_mod.run_action("sbx_net", {}, {"vars": {}})
check("undeclared host refuses", not ok and "network permissions" in detail, detail)

print("== events reach the child")
from aia.plugins import events as events_mod  # noqa: E402
events_mod.emit("llm.call.finished", {"provider": "unit", "tokens": 42,
                                      "agent_id": 7})
events_file = DATA / "plugins" / "sbx-test" / "events.jsonl"
deadline = time.time() + 5
got = []
while time.time() < deadline and not got:
    if events_file.exists():
        got = [json.loads(x) for x in
               events_file.read_text(encoding="utf-8").splitlines() if x.strip()]
    if not got:
        time.sleep(0.1)
check("bus event forwarded to child", bool(got), "no events.jsonl line in 5s")
check("event payload intact",
      bool(got) and got[-1].get("provider") == "unit" and got[-1].get("tokens") == 42,
      str(got[-1]) if got else "")

print("== oom: rlimit answers, child survives")
ok, detail = actions_mod.run_action("sbx_oom", {}, {"vars": {}})
check("2GB allocation refused", not ok and "MemoryError" in detail, detail)
check("child still alive after oom", mgr._loaded["sbx-test"].host.alive)
ok, detail = actions_mod.run_action("sbx_echo", {"text": "again"}, {"vars": {}})
check("echo still works after oom", ok, detail)

print("== die-hard: child killed -> degraded, kernel alive")
row_before = db.one("SELECT status FROM plugins WHERE name='sbx-test'")
check("pre-kill status loaded", row_before["status"] == "loaded", str(dict(row_before)))
ok, detail = actions_mod.run_action("sbx_die", {}, {"vars": {}})
check("die action fails with reason", not ok and "died" in detail, detail)
row = db.one("SELECT status, error FROM plugins WHERE name='sbx-test'")
check("plugin degraded after kill", row["status"] == "degraded", str(dict(row)))
check("death reason recorded", "SIGKILL" in (row["error"] or ""), row["error"] or "")
bell = db.q("SELECT message FROM events WHERE kind='sandbox' AND message LIKE '%died%' "
            "ORDER BY id DESC LIMIT 1")
check("sandbox kill in the event bell", bool(bell), "no kind=sandbox died line")
ok, detail = actions_mod.run_action("sbx_echo", {"text": "x"}, {"vars": {}})
check("calls to a dead sandbox refuse", not ok, detail)
mgr.unload("sbx-test", silent=True)
ok, msg = mgr.load("sbx-test")
check("reload after death", ok, msg)
ok, detail = actions_mod.run_action("sbx_echo", {"text": "fresh"}, {"vars": {}})
check("fresh child answers", ok and json.loads(detail)["echo"] == "fresh", detail)

print("== wall clock: infinite loop -> watchdog kill")
t0 = time.time()
ok, detail = actions_mod.run_action("sbx_spin", {}, {"vars": {}})
took = time.time() - t0
check("spin killed", not ok and "wall-clock timeout" in detail, detail)
check("kill within the timeout", 2.0 <= took <= 12.0, f"{took:.1f}s")
row = db.one("SELECT status FROM plugins WHERE name='sbx-test'")
check("plugin degraded after wall-clock kill", row["status"] == "degraded")
ok, detail = actions_mod.run_action("normal_ping", {}, {"vars": {}})
check("kernel alive: in-process plugin still answers", ok and detail == "pong", detail)
mgr.unload("sbx-test", silent=True)

print("== fail-loud: AIA_SANDBOX=0 refuses, never falls back")
code = (
    "import os, sys, json;"
    "os.environ['AIA_SANDBOX']='0';"
    f"sys.path.insert(0, {str(ROOT)!r});"
    "from aia.plugins import manager as m;"
    "ok, msg = m.load('sbx-test');"
    "print(json.dumps({'ok': ok, 'msg': msg}))"
)
env = dict(os.environ)
env["AIA_SANDBOX"] = "0"
env["AIA_PLUGINS_DIR"] = str(PLUGINS)
env["AIA_DATA_DIR"] = str(DATA)   # same instance db: the row exists, enabled
env.pop("AIA_SBX_CANARY", None)
proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                      text=True, env=env, timeout=60, cwd=str(ROOT))
out = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else "{}"
res = json.loads(out)
check("refused when sandbox off", res["ok"] is False
      and "sandbox unavailable" in res["msg"], res["msg"] + (proc.stderr[-200:] if not res["ok"] and "sandbox unavailable" not in res["msg"] else ""))

print("== in-process: sandbox: false unchanged")
ok, msg = mgr.load("sbx-normal")
check("normal plugin loads", ok, msg)
check("no host for in-process", mgr._loaded["sbx-normal"].host is None)
ok, detail = actions_mod.run_action("normal_ping", {}, {"vars": {}})
check("normal action works", ok and detail == "pong", detail)

mgr.shutdown()
shutil.rmtree(TMP, ignore_errors=True)

print()
if FAILED:
    print(f"== test_sandbox FAILED ({len(FAILED)}):")
    for f in FAILED:
        print(f"   - {f}")
    sys.exit(1)
print("== test_sandbox ALL GREEN")
