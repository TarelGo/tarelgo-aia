# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo Forge — the plugin surface of the visual plugin constructor.

The heavy lifting lives in forge_core.py (validation + generation, Jinja2
templates, no HTTP). This entry module exposes two Action Tree actions:

  forge_validate {graph: {...}}  -> forge_findings: the findings list
  forge_generate {graph: {...}, overwrite: "true|false"} -> the generated
      package written into THIS plugin's fs jail (forge-out/<name>/)

Both run on the plugin worker pool with the kernel's hard timeouts; neither
executes generated code; nothing leaves the jail. The /forge admin UI is
mounted by the kernel (aia/web/routes_forge.py) and calls the same core —
the UI never gains privileges the plugin does not have. Installing into
plugins/ is a kernel-route decision behind the admin session + CSRF and the
allow_install_into_plugins switch (default off), never a plugin action.
"""
import importlib.util
import json
import pathlib
from pathlib import Path

_CORE_PATH = Path(__file__).resolve().parent / "forge_core.py"


def _core():
    """Load forge_core.py by path (plugin folders are not importable
    packages). Cached on the module; a changed file re-loads on restart."""
    global _forge_core  # noqa: PLW0603
    try:
        return _forge_core
    except NameError:
        pass
    spec = importlib.util.spec_from_file_location("plugin_forge_core", _CORE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    _forge_core = module
    return _forge_core


VERSION = "1.0.0"


def on_load(ctx) -> None:
    core = _core()
    ctx.log("info", f"plugin-forge {VERSION} ready — core {core.FORGE_VERSION}, "
                    f"templates: {', '.join(core.TEMPLATES)}")


def on_unload(ctx) -> None:
    ctx.log("info", "plugin-forge unloaded")


def action_forge_validate(params: dict, ctx):
    """Validate a graph; returns (ok, forge_findings)."""
    core = _core()
    graph = params.get("graph") if isinstance(params, dict) else None
    if graph is None:
        raw = params.get("graph_json") if isinstance(params, dict) else None
        if isinstance(raw, str):
            try:
                graph = json.loads(raw)
            except ValueError:
                return False, "forge_validate: params.graph is not valid JSON"
    if graph is None:
        return False, "forge_validate: params.graph (the canvas JSON) is required"
    findings = core.validate_graph(graph)
    return True, {"forge_findings": findings,
                  "forgeable": not any(f["level"] == "error" for f in findings)}


def action_forge_generate(params: dict, ctx):
    """Generate the package into the fs jail: forge-out/<name>/. Refuses
    invalid graphs, duplicate names (unless overwrite) and anything that
    tries to escape the jail."""
    core = _core()
    graph = params.get("graph") if isinstance(params, dict) else None
    if graph is None:
        return False, "forge_generate: params.graph (the canvas JSON) is required"
    overwrite = str(params.get("overwrite", "false")).lower() in ("1", "true", "yes")
    out_dir = ctx.data_path("forge-out")
    try:
        result = core.write_package(graph, Path(out_dir), overwrite=overwrite)
    except core.ForgeError as exc:
        ctx.log("warn", f"forge_generate refused: {exc}")
        return False, f"forge_generate: {exc}"
    ctx.log("info", f"forge generated '{result['name']}' into {result['dir']} "
                    f"({len(result['files'])} files, manifest {result['manifest_sha256'][:12]})")
    return True, result
