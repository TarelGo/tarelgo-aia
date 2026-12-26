"""Offline fixtures for tarelgo-desk — a fake kernel context, no AIA.

The FakeCtx mimics the AIA PluginContext surface the desk touches:
data_path() jail (absolute paths and '..' refused, resolves to pathlib
inside the private dir), config() strings, log() lines, event_emit() bus.
The plugin entry module loads standalone under a unique module name
(the adapters' rule) — no sys.path games, no name collisions.
"""
import importlib.util
import pathlib
import sys

import pytest

PLUGIN_DIR = pathlib.Path(__file__).resolve().parent.parent
MODULE_PATH = PLUGIN_DIR / "plugin.py"
REPO = PLUGIN_DIR.parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))          # so `import aia...` works


def load_module(unique_name: str = "tarelgo_desk_main"):
    spec = importlib.util.spec_from_file_location(unique_name, MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[unique_name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeCtx:
    """Minimal PluginContext stand-in for offline tests."""

    def __init__(self, base: pathlib.Path):
        self._base = base / "data" / "plugins" / "tarelgo-desk"
        self._cfg: dict[str, str] = {}
        self.logs: list[tuple[str, str]] = []
        self.events: list[tuple[str, dict | None]] = []

    def data_path(self, rel: str = "") -> pathlib.Path:
        rel = str(rel or "").strip().strip("/")
        if rel.startswith("/") or ".." in rel.split("/"):
            raise PermissionError(f"path escapes the sandbox: {rel}")
        p = (self._base / rel).resolve() if rel else self._base.resolve()
        base = self._base.resolve()
        if base != p and base not in p.parents:
            raise PermissionError(f"path escapes the sandbox: {rel}")
        return p

    def config(self, key: str) -> str:
        return self._cfg.get(key, "")

    def log(self, level: str, message: str) -> None:
        self.logs.append((level, message))

    def event_emit(self, event: str, data: dict | None = None) -> int:
        self.events.append((event, data))
        return len(self.events)


@pytest.fixture()
def ctx(tmp_path: pathlib.Path) -> FakeCtx:
    return FakeCtx(tmp_path)


@pytest.fixture()
def desk(ctx: FakeCtx):
    mod = load_module()
    mod.CTX = None
    mod.on_load(ctx)
    yield mod
    mod.on_unload(ctx)
    mod.CTX = None
