"""Load the plugin entry module standalone and provide a fake kernel context.

The FakeCtx mimics the AIA PluginContext surface channel-relay uses:
log / config / secret / data_path. No network, no kernel needed — every
network-facing helper is monkeypatched per test.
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

    def __init__(self, cfg=None, secrets=None):
        self._cfg = dict(cfg or {})
        self._secrets = dict(secrets or {})
        self.logs = []
        self._tmp = Path(tempfile.mkdtemp(prefix="tarelgo-relay-test-"))

    def log(self, level, msg):
        self.logs.append((level, str(msg)))

    def config(self, key):
        return self._cfg.get(key)

    def secret(self, key):
        if key not in self._secrets:
            raise Exception("unset secret: " + key)
        return self._secrets[key]

    def data_path(self, rel=""):
        p = self._tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        return p if rel else self._tmp


_counter = itertools.count()


@pytest.fixture()
def relay():
    return load_module(f"tarelgo_relay_{next(_counter)}")


@pytest.fixture()
def ctx(relay):
    fake = FakeCtx(secrets={"tg_bot_token": "TESTTGTOKEN",
                            "max_bot_token": "TESTMAXTOKEN"})
    fake._cfg["relay_media"] = "1"
    relay.CTX = fake
    return fake


def add_source(relay, ctx, **over):
    params = {"op": "add", "name": "cats", "kind": "telegram_public",
              "channel": "@daily_cat_clips", "target_kind": "max",
              "target_chat": "-100555"}
    params.update(over)
    return relay.action_relay_source(params, {"vars": {}})
