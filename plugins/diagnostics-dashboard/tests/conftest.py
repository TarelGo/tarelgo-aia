"""Load the plugin entry module standalone and provide a fake kernel context.

The FakeCtx mimics the AIA PluginContext surface diagnostics-dashboard uses:
log / config / data_path / event_emit / action_call (with per-action handlers
so tests simulate net-doctor, tarelgo-logs and their failures). No network,
no kernel, no dependencies needed.
"""
import importlib.util
import json
import sys
import tempfile
import itertools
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
    """Minimal PluginContext stand-in for offline tests.

    handlers: {action_name: callable(params) -> payload} — the canned
    dependency answers. An action missing from handlers raises KeyError,
    which the plugin treats as "dependency unavailable" (fail-degraded).
    """

    def __init__(self, cfg=None, handlers=None):
        self._cfg = dict(cfg or {})
        self.logs = []
        self.events = []
        self.calls = []
        self.handlers = dict(handlers or {})
        self.enabled = []
        self._tmp = Path(tempfile.mkdtemp(prefix="tarelgo-dash-test-"))

    def log(self, level, msg):
        self.logs.append((level, msg))

    def config(self, key):
        return self._cfg.get(key)

    def action_call(self, act, params):
        self.calls.append({"act": act, "params": params})
        if act not in self.handlers:
            raise KeyError(f"plugin disabled or unknown action: {act}")
        return self.handlers[act](params)

    # pride control hooks (auto-enable path)
    def plugin_enable(self, name):
        self.enabled.append(name)

    def data_path(self, rel):
        p = self._tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return str(p)

    def event_emit(self, name, data):
        self.events.append((name, data))

    def audit_lines(self):
        path = Path(self.data_path("audit.jsonl"))
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def ok(payload):
    return (True, payload)


_counter = itertools.count()


@pytest.fixture()
def dash():
    return load_module(f"tarelgo_dash_main_{next(_counter)}")


@pytest.fixture()
def ctx(dash):
    fake = FakeCtx()
    dash.TARELGO.bind(fake)
    return fake


NET_OK = ok({"net": "ok", "latency_ms": 42})
LOG_HEALTH_OK = ok({"status": "green"})
LOG_STATS_OK = ok({"lines": 1000, "errors_24h": 2})
LLM_OK = ok({"status": "200"})
