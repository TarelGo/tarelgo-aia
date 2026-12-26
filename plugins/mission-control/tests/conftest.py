"""Load the plugin entry module standalone and provide a fake kernel context.

The FakeCtx mimics the AIA PluginContext surface mission-control uses:
log / config / data_path / pride_list / tasks_submit. No network, no
kernel needed — the fetch layer is monkeypatched per test.
"""
import importlib.util
import itertools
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

    def __init__(self, cfg=None, roster=None):
        self._cfg = dict(cfg or {})
        self.roster = roster or [
            {"id": 1, "name": "Scout", "breed": "aia", "status": "active"},
            {"id": 2, "name": "Scribe", "breed": "neuro", "status": "active"},
        ]
        self.logs = []
        self.submitted = []          # (agent_id, name, tree, priority)
        self.tasks_ok = True
        self._tmp = Path(tempfile.mkdtemp(prefix="tarelgo-mc-test-"))

    def log(self, level, msg):
        self.logs.append((level, str(msg)))

    def config(self, key):
        return self._cfg.get(key)

    def data_path(self, rel=""):
        p = self._tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return p if rel else self._tmp

    def pride_list(self):
        return list(self.roster)

    def tasks_submit(self, agent_id, name, tree, priority=0):
        self.submitted.append({"agent_id": agent_id, "name": name,
                               "tree": tree, "priority": priority})
        if not self.tasks_ok:
            return False, "kernel refused (simulated)"
        return True, f"task #{100 + len(self.submitted)}"


_counter = itertools.count()


@pytest.fixture()
def mc():
    return load_module(f"tarelgo_mc_{next(_counter)}")


@pytest.fixture()
def ctx(mc):
    fake = FakeCtx()
    mc.CTX = fake
    fake._cfg["mc_source_hosts"] = ""       # public web allowed
    return fake


@pytest.fixture()
def grounded(mc):
    """Every network fetch returns deterministic material."""
    mc._fetch = lambda url: ("Ground material: the crate is blue.", "")
    mc._fetch_rss = lambda url: ("1. Feed item one\n   link: x", "")
    return mc
