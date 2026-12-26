"""Load the ways-pro entry module standalone (no kernel, no DB)."""
import importlib.util
import sys
from pathlib import Path

import yaml

PLUGIN_DIR = Path(__file__).resolve().parent.parent


def load_manifest() -> dict:
    return yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text(encoding="utf-8"))


def load_module(unique_name: str):
    spec = importlib.util.spec_from_file_location(unique_name, PLUGIN_DIR / "plugin.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    def __init__(self):
        self.logs = []

    def log(self, level, msg):
        self.logs.append((level, msg))
