"""Load the plugin entry module standalone and provide a fake kernel context.

The FakeCtx mimics the AIA PluginContext surface the composer uses:
log / config / data_path / approval_request / approval_result /
tasks_submit / tasks_status / pride_list / event_emit. No network, no
kernel needed.
"""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "plugin.py"


def load_module(unique_name: str):
    spec = importlib.util.spec_from_file_location(unique_name, MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    """Minimal PluginContext stand-in for offline tests."""

    def __init__(self, cfg=None):
        self._cfg = dict(cfg or {})
        self.logs = []
        self.events = []
        self.requests = []          # approval_request calls
        self._approval_results = {}
        self.submitted = []         # tasks_submit calls (agent_id, name, tree)
        self._tasks_ok = True
        self.roster = [
            {"id": 1, "name": "Prime", "breed": "aia", "status": "active"},
            {"id": 2, "name": "Hunter-01", "breed": "aiki", "status": "active"},
            {"id": 3, "name": "Ghost", "breed": "neuro", "status": "paused"},
        ]
        self._runs = {}
        self._tmp = Path(tempfile.mkdtemp(prefix="tarelgo-composer-test-"))

    # -- config ----------------------------------------------------------
    def config(self, key):
        return self._cfg.get(key)

    def set(self, key, value):
        self._cfg[key] = value

    # -- misc --------------------------------------------------------------
    def log(self, level, msg):
        self.logs.append((level, msg))

    def data_path(self, rel):
        p = self._tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return str(p)

    def event_emit(self, name, data):
        self.events.append((name, data))

    # -- approvals (API 2.0) -------------------------------------------------
    def approval_request(self, prompt, ttl_hours=24):
        aid = 100 + len(self.requests)
        self.requests.append({"id": aid, "prompt": prompt,
                              "ttl_hours": ttl_hours})
        return aid

    def approval_result(self, aid):
        return self._approval_results.get(aid, "pending")

    def verdict(self, aid, result):
        self._approval_results[aid] = result

    # -- tasks (API 1.3) ------------------------------------------------------
    def tasks_submit(self, agent_id, name, tree):
        if not self._tasks_ok:
            return False, "daily submission cap reached"
        self.submitted.append({"agent_id": agent_id, "name": name,
                               "tree": tree})
        task_id = 500 + len(self.submitted)
        self._runs[task_id] = [
            {"id": task_id * 10, "mode": "patrol", "status": "done",
             "error": None},
            {"id": task_id * 10 + 1, "mode": "patrol", "status": "failed",
             "error": "watchdog: action 'page_check' exceeded 240s"},
        ]
        return True, f"task #{task_id} created and started"

    def tasks_status(self, task_id, limit=5):
        return self._runs.get(int(task_id), [])[:limit]

    # -- pride (API 1.3) -------------------------------------------------------
    def pride_list(self):
        return [dict(a) for a in self.roster]

    # -- helpers ------------------------------------------------------------
    def emitted(self, name):
        return [d for (n, d) in self.events if n == name]

    def journal_lines(self):
        path = Path(self.data_path("plans.jsonl"))
        if not path.exists():
            return []
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line]

    def audit_lines(self):
        path = Path(self.data_path("audit.jsonl"))
        if not path.exists():
            return []
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line]

    def gates_file(self):
        path = Path(self.data_path("gates.json"))
        if not path.exists():
            return {"gates": []}
        return json.loads(path.read_text(encoding="utf-8"))


import itertools

_counter = itertools.count()


@pytest.fixture()
def composer():
    return load_module(f"tarelgo_composer_main_{next(_counter)}")


@pytest.fixture()
def ctx(composer):
    fake = FakeCtx()
    composer.on_load(fake)
    yield fake
    composer.on_unload(fake)


GOOD_PLAN = {
    "op": "THEN",
    "items": [
        {"act": "page_check", "params": {"url": "https://example.com/pricing"}},
        {"act": "generate_text", "params": {"prompt": "summarize {read_text}"}},
        {"act": "notify_send", "params": {"channel": "telegram",
                                          "message": "{text}"}},
    ],
}

SIDE_EFFECT_PLAN = {
    "op": "THEN",
    "items": [
        {"act": "generate_text", "params": {"prompt": "draft"}},
        {"act": "wait_approval", "params": {"prompt": "post?", "via": "telegram"}},
        {"act": "tg_post", "params": {"text": "{text}"}},
    ],
}

SIDE_EFFECT_NO_HITL = {
    "op": "THEN",
    "items": [
        {"act": "generate_text", "params": {"prompt": "draft"}},
        {"act": "tg_post", "params": {"text": "{text}"}},
    ],
}
