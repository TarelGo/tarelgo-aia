"""TarelGo AIA — plugin manifest (plugin.yaml) parsing and validation.

Hand-rolled validator on purpose: plugin manifests are a small, fixed
surface, and the kernel must stay dependency-light. PyYAML is already a
core dependency (registry YAML export/import), so nothing new is added.

Manifest contract (Plugin API 1.0 .. 1.3):

    name: example-hello          # [a-z][a-z0-9-]{1,31}, unique
    version: 1.0.0               # free-form but required
    api: ">=1.0"                 # Plugin API constraint (only >= supported)
    description: short text
    entry: plugin.py             # python module file inside the plugin dir
    permissions:                 # declarative, capability-scoped
      network: []                #   hostnames the plugin's ctx.http() may call
      secrets: []                #   secret keys the plugin may read
      fs: false                  #   data dir under data/plugins/<name>/
      approvals: false           #   HITL transport: list/resolve pending approvals
      tasks: false               #   API 1.3: create kernel tasks + read their runs
      pride: false               #   API 1.3: read the pride roster (agents)
      config:                    #   admin-editable settings shown on the Plugins page
        - {key: chat_id, title: "Chat to serve", default: "",
           tip: "Shown as a hover tooltip next to the field (API 1.2+)"}
    actions:                     # new Action Tree node types
      - name: hello_ping
        description: ...
        function: action_hello_ping   # callable in the entry module
"""
import re

import yaml

from .. import config

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
API_RE = re.compile(r"^>=(\d+)\.(\d+)$")
ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\.py$")
ACTION_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
FUNC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
SECRET_KEY_RE = re.compile(r"^[a-z0-9_]{1,32}$")
CONFIG_KEY_RE = re.compile(r"^[a-z0-9_]{1,32}$")

TOP_LEVEL = {"name", "version", "api", "description", "entry", "permissions", "actions"}
PERM_KEYS = {"network", "secrets", "fs", "approvals", "config",
              "tasks", "pride"}
CONFIG_KEYS = {"key", "title", "default", "tip"}   # tip: hover tooltip (API 1.2+)
ACTION_KEYS = {"name", "description", "function"}

RESERVED_NAMES = {"core", "aia", "system"}


class PluginSpecError(ValueError):
    pass


def _api_tuple(constraint: str) -> tuple[int, int]:
    m = API_RE.match(constraint)
    if not m:
        raise PluginSpecError(f"api must look like '>=1.0', got {constraint!r}")
    return int(m.group(1)), int(m.group(2))


def _api_compatible(constraint: str) -> bool:
    """Plugin must demand no more than the kernel provides: a plugin built
    for >=2.0 cannot load on a 1.x kernel; >=1.x on 1.x is fine."""
    major, minor = _api_tuple(constraint)
    k_major, k_minor = (int(x) for x in config.PLUGIN_API_VERSION.split("."))
    return (major, minor) <= (k_major, k_minor)


def parse(path) -> dict:
    """Validate and normalize a plugin.yaml. Raises PluginSpecError."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise PluginSpecError(f"invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise PluginSpecError("manifest must be a YAML mapping")

    unknown = set(data) - TOP_LEVEL
    if unknown:
        raise PluginSpecError(f"unknown manifest keys: {sorted(unknown)}")

    name = data.get("name") or ""
    if not NAME_RE.match(name):
        raise PluginSpecError(f"bad plugin name {name!r}: lowercase letters, digits, hyphens, 2-32 chars")
    if name in RESERVED_NAMES:
        raise PluginSpecError(f"plugin name {name!r} is reserved")

    version = data.get("version")
    if not isinstance(version, str) or not version.strip():
        raise PluginSpecError("version is required (e.g. 1.0.0)")

    api = data.get("api")
    if not isinstance(api, str) or not api.strip():
        raise PluginSpecError('api is required, e.g. api: ">=1.0"')
    if not _api_compatible(api.strip()):
        raise PluginSpecError(
            f"plugin needs Plugin API {api.strip()}, this kernel provides "
            f">={config.PLUGIN_API_VERSION}")

    entry = data.get("entry") or "plugin.py"
    if not isinstance(entry, str) or not ENTRY_RE.match(entry):
        raise PluginSpecError(f"bad entry {entry!r}: a python file like plugin.py")

    perms_in = data.get("permissions") or {}
    if not isinstance(perms_in, dict):
        raise PluginSpecError("permissions must be a mapping")
    unknown_p = set(perms_in) - PERM_KEYS
    if unknown_p:
        raise PluginSpecError(f"unknown permission keys: {sorted(unknown_p)}")
    permissions = {
        "network": [], "secrets": [], "fs": bool(perms_in.get("fs", False)),
        "approvals": bool(perms_in.get("approvals", False)),
        "tasks": bool(perms_in.get("tasks", False)),
        "pride": bool(perms_in.get("pride", False)),
        "config": [],
    }
    if "approvals" in perms_in and not isinstance(perms_in["approvals"], bool):
        raise PluginSpecError("permissions.approvals must be a boolean")
    for flag in ("tasks", "pride"):
        if flag in perms_in and not isinstance(perms_in[flag], bool):
            raise PluginSpecError(f"permissions.{flag} must be a boolean")
    for i, c in enumerate(perms_in.get("config") or []):
        if not isinstance(c, dict):
            raise PluginSpecError(f"permissions.config[{i}] must be a mapping")
        unknown_c = set(c) - CONFIG_KEYS
        if unknown_c:
            raise PluginSpecError(f"permissions.config[{i}]: unknown keys {sorted(unknown_c)}")
        ckey = str(c.get("key") or "")
        if not CONFIG_KEY_RE.match(ckey):
            raise PluginSpecError(
                f"permissions.config[{i}]: bad key {ckey!r}: lowercase letters/digits/underscore")
        permissions["config"].append({
            "key": ckey,
            "title": str(c.get("title") or ckey)[:100],
            "default": str(c.get("default") or "")[:200],
            "tip": str(c.get("tip") or "")[:300],
        })
    for host in perms_in.get("network") or []:
        if not isinstance(host, str) or not HOST_RE.match(host.strip().lower()):
            raise PluginSpecError(f"bad network permission: {host!r}")
        permissions["network"].append(host.strip().lower())
    for key in perms_in.get("secrets") or []:
        if not isinstance(key, str) or not SECRET_KEY_RE.match(key):
            raise PluginSpecError(f"bad secret key {key!r}: lowercase letters/digits/underscore")
        permissions["secrets"].append(key)

    actions = []
    for i, a in enumerate(data.get("actions") or []):
        if not isinstance(a, dict):
            raise PluginSpecError(f"actions[{i}] must be a mapping")
        unknown_a = set(a) - ACTION_KEYS
        if unknown_a:
            raise PluginSpecError(f"actions[{i}]: unknown keys {sorted(unknown_a)}")
        aname = a.get("name") or ""
        if not ACTION_NAME_RE.match(aname):
            raise PluginSpecError(f"actions[{i}]: bad action name {aname!r}")
        actions.append({
            "name": aname,
            "description": str(a.get("description") or "")[:200],
            "function": a.get("function") or f"action_{aname}",
        })
        if not FUNC_RE.match(actions[-1]["function"]):
            raise PluginSpecError(f"actions[{i}]: bad function name {actions[-1]['function']!r}")

    return {
        "name": name,
        "version": version.strip(),
        "api": api.strip(),
        "description": str(data.get("description") or "")[:300],
        "entry": entry,
        "permissions": permissions,
        "actions": actions,
    }
