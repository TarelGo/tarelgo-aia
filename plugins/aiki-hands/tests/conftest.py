"""Load the aiki-hands plugin entry module standalone and provide a fake
kernel context plus a fake hands bridge.

The FakeCtx mimics the AIA PluginContext surface aiki-hands uses: log /
config / data_path / pride_list / tasks_submit / tasks_status /
pride_control / event_emit / secret / http / approval_request /
approval_result. No network, no kernel, no pyautogui needed — the bridge
layer is faked at ctx.http and is driven per-test by setting
`fake.bridge_mode` (or `fake.do_behavior`) to control what /api/do
returns. The clock/HITL threads are never started in tests (on_load is
not called); run execution is invoked synchronously via
`module._execute_run(run_id)`.
"""
import base64
import importlib.util
import itertools
import json
import sys
import tempfile
import time
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "plugin.py"

# 1x1 transparent png, base64
PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
           "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==")


def load_module(unique_name: str):
    spec = importlib.util.spec_from_file_location(unique_name, MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    """Minimal PluginContext + hands-bridge stand-in for offline tests."""

    def __init__(self, cfg=None, roster=None):
        self._cfg = dict(cfg or {})
        self._cfg.setdefault("ah_bridge_url", "http://127.0.0.1:8797")
        self.roster = roster or [
            {"id": 1, "name": "Scout", "breed": "aia", "status": "active"},
            {"id": 2, "name": "Scribe", "breed": "neuro", "status":
             "active"},
        ]
        self.logs = []
        self.submitted = []          # tasks_submit records
        self.tasks_ok = True
        self.kill_switch = False
        self.paused_squads = []
        self.events = []             # (event, data)
        self.secrets = {"ah_bridge_token": "tok-123"}
        self.approvals = {}          # id -> verdict
        self._next_approval = itertools.count(100)
        self._tmp = Path(tempfile.mkdtemp(prefix="tarelgo-ah-test-"))
        # bridge simulation
        self.bridge_mode = "ok"      # ok | down | badjson | refused
        self.do_behavior = None      # callable(payload) -> dict
        self.do_calls = []           # every /api/do payload seen

    # -- kernel surface
    def log(self, level, msg):
        self.logs.append((level, str(msg)))

    def config(self, key):
        return self._cfg.get(key)

    def data_path(self, rel=""):
        p = self._tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return p if rel else self._tmp

    def secret(self, key):
        if key not in self.secrets:
            raise PermissionError(f"unset secret: {key}")
        return self.secrets[key]

    def pride_list(self):
        return list(self.roster)

    def tasks_submit(self, agent_id, name, tree, priority=0):
        self.submitted.append({"agent_id": agent_id, "name": name,
                               "tree": tree, "priority": priority})
        if not self.tasks_ok:
            return False, "kernel refused (simulated)"
        return True, f"task #{200 + len(self.submitted)}"

    def tasks_status(self, task_id, limit=5):
        return {"ok": True, "task": {"id": int(task_id), "name": "Hands",
                                     "agent_id": 1, "status": "active"},
                "runs": []}

    def pride_control(self, action, squad="", by=""):
        if action == "state":
            return {"kill_switch": self.kill_switch,
                    "paused_squads": list(self.paused_squads)}
        if action == "stop_all":
            self.kill_switch = True
        elif action == "resume_all":
            self.kill_switch = False
        elif action == "squad_pause" and squad:
            if squad not in self.paused_squads:
                self.paused_squads.append(squad)
        elif action == "squad_resume" and squad:
            self.paused_squads = [s for s in self.paused_squads
                                  if s != squad]
        else:
            raise ValueError(f"unknown pride_control action {action!r}")
        return {"kill_switch": self.kill_switch,
                "paused_squads": list(self.paused_squads)}

    def event_emit(self, event, data=None):
        self.events.append((event, dict(data or {})))
        return 1

    # -- approvals surface (web-eye pattern)
    def approval_request(self, prompt, ttl_hours=12):
        aid = next(self._next_approval)
        self.approvals[str(aid)] = "pending"
        self.last_approval_prompt = str(prompt)
        return aid

    def approval_result(self, approval_id):
        return self.approvals.get(str(approval_id), "pending")

    # -- network surface: the hands bridge lives here
    def http(self, method, url, headers=None, body="", timeout=30):
        assert method == "POST"
        if self.bridge_mode == "down":
            raise ConnectionError("connection refused (simulated)")
        if self.bridge_mode == "refused":
            return {"ok": False, "status": 403, "text": "",
                    "error": "403"}
        if self.bridge_mode == "badjson":
            return {"ok": True, "status": 200, "text": "{not json",
                    "error": ""}
        path = url.rsplit("/", 1)[-1]
        try:
            payload = json.loads(body) if body else {}
        except ValueError:
            payload = {}
        if path == "health":
            if not self._token_ok(headers):
                return {"ok": False, "status": 403, "text": "",
                        "error": "403"}
            return {"ok": True, "status": 200, "error": "",
                    "text": json.dumps({"ok": True, "platform":
                                        "TestOS", "screen": [1920, 1080],
                                        "failsafe": True,
                                        "recording": False})}
        if path == "validate":
            return {"ok": True, "status": 200, "error": "",
                    "text": json.dumps({"ok": True, "error": ""})}
        if path == "screen":
            return {"ok": True, "status": 200, "error": "",
                    "text": json.dumps({"ok": True, "shot_b64": PNG_B64,
                                        "screen": [1920, 1080]})}
        if path == "do":
            if not self._token_ok(headers):
                return {"ok": False, "status": 403, "text": "",
                        "error": "403"}
            self.do_calls.append(payload)
            if self.do_behavior is not None:
                result = self.do_behavior(payload)
            elif self.bridge_mode == "fail":
                result = {"ok": False, "error": "simulated step failure",
                          "detail": "", "ms": 3}
            elif self.bridge_mode == "failsafe":
                result = {"ok": False, "error": ("FAILSAFE: mouse hit a "
                         "screen corner — the run aborts (pyautogui "
                         "failsafe)"), "detail": "", "ms": 3}
            else:
                result = {"ok": True, "detail": "done (fake bridge)",
                          "ms": 5}
            if self.bridge_mode == "shot" and result.get("ok"):
                result["shot_b64"] = PNG_B64
            return {"ok": True, "status": 200, "error": "",
                    "text": json.dumps(result)}
        return {"ok": False, "status": 404, "text": "", "error": "404"}

    def _token_ok(self, headers):
        return bool(headers) and headers.get("X-Hands-Token") == \
            self.secrets.get("ah_bridge_token")


_counter = itertools.count()


@pytest.fixture()
def ah():
    mod = load_module(f"tarelgo_ah_{next(_counter)}")
    mod._STOP.set()          # keep the (never started) loops inert
    yield mod
    mod._STOP.clear()


@pytest.fixture()
def ctx(ah):
    fake = FakeCtx()
    ah.CTX = fake
    fake._cfg["ah_scheduler_enabled"] = "0"
    return fake


@pytest.fixture()
def bridge_ok(ctx):
    ctx.bridge_mode = "ok"
    return ctx


@pytest.fixture()
def deck(ah, ctx):
    """The sidecar panel module bound to the plugin, on an ephemeral port."""
    mod = ah._deck_mod()
    mod.set_plugin(ah)
    mod.stop()
    url = mod.start(bind="127.0.0.1", port=0)
    yield mod, url
    mod.stop()


def make_template(ah, ctx, name="t1", steps=None, **kw):
    """Save one template through the real action (full validation path)."""
    if steps is None:
        steps = [
            {"type": "move", "x": 100, "y": 100, "duration_ms": 100,
             "relative": False},
            {"type": "click", "x": 100, "y": 100, "button": "left",
             "clicks": 1, "duration_ms": 120},
            {"type": "wait", "ms": 200},
        ]
    params = {"name": name, "steps": json.dumps(steps)}
    params.update(kw)
    out = {}
    ok, detail = ah.ah_template_add(params, out)
    assert ok, detail
    return ah._template_by_name(name)
