"""TarelGo AIA v1.2.0 — plugin suite for the two 1.2.0 pack plugins.

  - tarelgo-hub          — federation/hub state actions over the kernel
                           (manifest valid, actions answer honestly in every
                           membership state: local-only, hosting, joined)
  - diagnostics-station  — the Station/Radar address book per the spec:
                           CRUD, economical ping (min interval, daily fuse,
                           TTL cache, 429 backoff), stop-crank, statuses,
                           export without secrets, import merge, history,
                           HTML report

The plugins run against a fake plugin ctx (data_path jailed to a tmp dir,
ctx.http scripted) — no real network.

Run:  python3 tests/test_plugins_v120.py     (expect ALL GREEN)
"""
import base64
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import time
import urllib.parse

os.environ["AIA_DATA_DIR"] = "/tmp/aia-plugins-v120"
os.environ["AIA_ADMIN_PATH"] = "panel-unit"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["TARELGO_FEDERATION_MODE"] = "core"
shutil.rmtree("/tmp/aia-plugins-v120", ignore_errors=True)
pathlib.Path("/tmp/aia-plugins-v120").mkdir(parents=True)
ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CHECKS = []


def check(name, cond, detail=""):
    CHECKS.append((name, bool(cond), detail))
    print(f"  [{'ok ' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))


import yaml  # noqa: E402


def load_plugin(folder):
    path = ROOT / "plugins" / folder
    manifest = yaml.safe_load((path / "plugin.yaml").read_text())
    assert manifest["name"] == folder, "manifest name must match the folder"
    spec = importlib.util.spec_from_file_location(folder.replace("-", "_"),
                                                 path / "plugin.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return manifest, mod


class FakeCtx:
    """Minimal plugin ctx: jailed data dir, scripted HTTP, config, secrets."""

    def __init__(self, tmp):
        self.tmp = pathlib.Path(tmp)
        self.logs = []
        self.http_calls = []
        self.http_script = []  # list of response dicts, popped per call
        self.secrets = {"openrouter_main": "sk-test-1234567890"}
        self.conf = {}

    def data_path(self, rel):
        p = (self.tmp / rel).resolve()
        assert str(p).startswith(str(self.tmp.resolve())), "fs escape"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def log(self, level, message):
        self.logs.append((level, message))

    def secret(self, key):
        if key not in self.secrets:
            raise KeyError(key)
        return self.secrets[key]

    def config(self, key):
        return self.conf.get(key, "")

    def http(self, method, url, headers=None, body=None, timeout=10):
        self.http_calls.append({"method": method, "url": url,
                                "headers": dict(headers or {})})
        script = self.http_script.pop(0) if self.http_script else {
            "ok": True, "status": 200}
        return {"ok": script.get("ok", True), "status": script.get("status", 200),
                "text": script.get("text", "{}"), "error": script.get("error")}


def run(mod, action, ctx, **params):
    fn = getattr(mod, f"action_{action.replace('.', '_')}")
    vars_box = {}
    ok, msg = fn(params, {"ctx": ctx, "vars": vars_box})
    return ok, msg, vars_box


print("== tarelgo-hub ==")
manifest, hubplug = load_plugin("tarelgo-hub")
check("manifest actions registered",
      {a["name"] for a in manifest["actions"]} == {
          "hub_status", "hub_federation_info", "hub_members",
          "hub_discovery_refresh", "hub_health", "hub_heartbeat"})
check("ships disabled (default_on false)", manifest["default_on"] is False)
ctx = FakeCtx(tempfile.mkdtemp(prefix="plughub-"))
ok, msg, _v = run(hubplug, "hub_status", ctx)
check("hub_status answers in local-only state", ok and "local_only" in msg, msg)
ok, msg, _v = run(hubplug, "hub_federation_info", ctx)
check("hub_federation_info honest when not a member", ok is False and "any federation" in msg)
ok, msg, _v = run(hubplug, "hub_members", ctx)
check("hub_members honest when not a member", ok is False and "not a member" in msg)

from aia import federation  # noqa: E402
fed = federation.create_federation()
ok, msg, _v = run(hubplug, "hub_status", ctx)
check("hub_status shows hosting state", ok and "joined" in msg and "role: core" in msg, msg)
ok, msg, _v = run(hubplug, "hub_federation_info", ctx)
check("hub_federation_info shows the federation", ok and fed["tgf"] in msg, msg)
ok, msg, _v = run(hubplug, "hub_members", ctx)
check("hub_members counts members", ok and "members: " in msg, msg)
hubplug.on_load(ctx)
check("on_load logs a line", any("tarelgo-hub" in m for _, m in ctx.logs))

print("== diagnostics-station: manifest ==")
manifest, st = load_plugin("diagnostics-station")
sctx = FakeCtx(tempfile.mkdtemp(prefix="plugst-"))
st.on_load(sctx)
names = {a["name"] for a in manifest["actions"]}
expected = {"station_list", "station_add", "station_edit", "station_remove",
            "station_ping", "station_ping_selected", "station_ping_all",
            "station_stop", "station_resume", "station_status",
            "station_export", "station_import", "station_history",
            "station_report"}
check("all spec actions present", expected <= names, str(expected - names))
check("fs: true (private data dir)", manifest["permissions"]["fs"] is True)
check("network allowlist has no wildcard", "*" not in manifest["permissions"]["network"])

print("== diagnostics-station: CRUD ==")
ok, msg, _v = run(st, "station_add", sctx, id="openrouter-deepseek-free",
              label="OpenRouter · DeepSeek Free", provider="openrouter",
              base_url="https://openrouter.ai/api/v1",
              model="deepseek/deepseek-chat:free", category="free",
              tags="llm,openrouter,free", api_key_ref="secret:openrouter_main")
check("station_add works", ok and "added" in msg, msg)
ok, msg, _v = run(st, "station_add", sctx, id="openrouter-deepseek-free",
              base_url="https://openrouter.ai/api/v1")
check("duplicate id refused", ok is False and "already exists" in msg)
ok, msg, _v = run(st, "station_add", sctx, id="groq",
                     base_url="https://api.groq.com/openai/v1", category="free")
check("second add ok", ok, msg)
ok, msg, _v = run(st, "station_list", sctx)
check("station_list returns the book", ok and _v["station"]["servers"] and len(_v["station"]["servers"]) == 2, msg)
ok, msg, _v = run(st, "station_add", sctx, id="bad", base_url="ftp://nope")
check("non-http base_url refused", ok is False and "http" in msg)
ok, msg, _v = run(st, "station_add", sctx, id="bad2", base_url="https://x", category="nope")
check("unknown category refused", ok is False and "category" in msg)
ok, msg, _v = run(st, "station_edit", sctx, id="groq", label="Groq · Llama")
check("station_edit works", ok and "updated" in msg, msg)

print("== diagnostics-station: ping (economical) ==")
sctx.http_script = [{"ok": True, "status": 200}]
ok, msg, res = run(st, "station_ping", sctx, id="openrouter-deepseek-free")
check("ping ok", ok and res["station_ping"]["status"] == "ok", msg)
check("ping used the model-list URL",
      sctx.http_calls[-1]["url"] == "https://openrouter.ai/api/v1/models",
      sctx.http_calls[-1]["url"])
check("ping carried the bearer key from api_key_ref",
      sctx.http_calls[-1]["headers"].get("Authorization") == "Bearer sk-test-1234567890")
n_calls = len(sctx.http_calls)
ok, msg, res = run(st, "station_ping", sctx, id="openrouter-deepseek-free")
check("re-ping within TTL served from cache",
      res["station_ping"].get("cached") is True and len(sctx.http_calls) == n_calls, msg)

# one fresh server per status scenario (each first ping hits the wire)
ok, msg, _v = run(st, "station_add", sctx, id="srv-401",
                  base_url="https://api.groq.com/openai/v1")
ok, msg, _v = run(st, "station_add", sctx, id="srv-429",
                  base_url="https://api.groq.com/openai/v1")
ok, msg, _v = run(st, "station_add", sctx, id="srv-down",
                  base_url="https://api.groq.com/openai/v1")
ok, msg, _v = run(st, "station_add", sctx, id="srv-back",
                  base_url="https://api.groq.com/openai/v1")
sctx.http_script = [{"ok": True, "status": 401}]
ok, msg, res = run(st, "station_ping", sctx, id="srv-401")
check("401 -> auth_failed", res["station_ping"]["status"] == "auth_failed", msg)
sctx.http_script = [{"ok": True, "status": 429}]
ok, msg, res = run(st, "station_ping", sctx, id="srv-429")
check("429 -> rate_limited + backoff window", res["station_ping"]["status"] == "rate_limited"
      and res["station_ping"]["next_allowed_at"] > time.time(), msg)
sctx.http_script = [{"ok": False, "status": 0, "error": "connect timeout"}]
ok, msg, res = run(st, "station_ping", sctx, id="srv-down")
check("network error -> down", res["station_ping"]["status"] == "down", msg)
sctx.http_script = [{"ok": True, "status": 200}]
ok, msg, res = run(st, "station_ping", sctx, id="srv-back")
check("200 fast -> ok", res["station_ping"]["status"] == "ok", msg)

# stale cache + min_interval -> refused with next_allowed_at (no HTTP)
sctx.conf["cache_ttl_sec"] = "0"
sctx.http_calls.clear()
ok, msg, res = run(st, "station_ping", sctx, id="srv-back")
check("stale cache inside min_interval -> refused locally",
      res["station_ping"].get("rate_limited_local") is True
      and len(sctx.http_calls) == 0, msg)
sctx.conf["cache_ttl_sec"] = "300"

print("== diagnostics-station: stop-crank ==")
ok, msg, _v = run(st, "station_stop", sctx)
check("stop-crank engages", ok and "engaged" in msg, msg)
ok, msg, _v = run(st, "station_ping_all", sctx)
check("ping_all refuses while stopped", ok is False and "ENGAGED" in msg, msg)
ok, msg, res = run(st, "station_ping", sctx, id="srv-back")
check("ping refuses while stopped", res["station_ping"].get("stopped") is True, msg)
ok, msg, _v = run(st, "station_resume", sctx)
check("resume releases", ok and "released" in msg, msg)

print("== diagnostics-station: ping_all batches ==")
sctx.http_script = [{"ok": True, "status": 200}] * 4
ok, msg, res = run(st, "station_ping_all", sctx, batch=2)
check("ping_all moves in batches and reports remaining",
      ok and "remaining" in msg and len(res["station_results"]["results"]) == 2, msg)

print("== diagnostics-station: status / history / export ==")
ok, msg, summ = run(st, "station_status", sctx)
check("station_status counts statuses", ok and summ["station_status"]["total"] >= 6, msg)
ok, msg, rows = run(st, "station_history", sctx)
check("station_history records real pings",
      ok and len(rows["station_history"]["rows"]) >= 3, msg)
ok, msg, data = run(st, "station_export", sctx)
check("station_export works", ok and len(data["station_export"]["servers"]) >= 6, msg)
check("export carries NO secret values",
      all("sk-test" not in json.dumps(s) for s in data["station_export"]["servers"]))
ok, msg, _v = run(st, "station_import", sctx, json=json.dumps(
    {"servers": [{"id": "openrouter-deepseek-free", "base_url": "https://openrouter.ai/api/v2",
                  "label": "OR moved"}]}))
check("station_import merges by id", ok and "updated" in msg, msg)
ok, msg, path = run(st, "station_report", sctx)
check("station_report writes HTML", ok and pathlib.Path(path["station_report"]["path"]).exists()
      and b"Station report" in pathlib.Path(path["station_report"]["path"]).read_bytes())

print("== tarelgo-hub manifest sanity for station ==")
check("station manifest name matches folder", manifest["name"] == "diagnostics-station")

print()
failed = [c for c in CHECKS if not c[1]]
for name, okk, detail in failed:
    print(f"FAILED: {name} {detail}")
print(f"{len(CHECKS) - len(failed)}/{len(CHECKS)} checks green")
if failed:
    sys.exit(1)
print("ALL GREEN")
