"""TarelGo AIA — the capability-scoped context handed to plugins.

A PluginContext is the ONLY supported way for a plugin to touch the world:

  ctx.log(level, message)          -> event bell (info|warn|error)
  ctx.data_path(rel)               -> jailed path inside data/plugins/<name>/
  ctx.http(method, url, ...)       -> HTTP restricted to declared network hosts
  ctx.secret(key)                  -> decrypted ONLY at call time, declared keys

Every capability is checked against the plugin's declared permissions from
plugin.yaml. Python cannot sandbox arbitrary code inside a process, so the
permissions gate the provided capabilities and make misuse loud and
auditable — they are not a security boundary against deliberately hostile
code. Rule of thumb, same as the whole ecosystem: install only plugins you
have read or trust. Review plugin.yaml before enabling anything.
"""
import pathlib

import httpx

from .. import config, crypto, db


class PermissionDenied(PermissionError):
    pass


LEVELS = {"info", "warn", "error"}
HTTP_TIMEOUT = 20.0


class PluginContext:
    def __init__(self, name: str, permissions: dict):
        self.plugin_name = name
        self.permissions = permissions

    # ---------------------------------------------------------------- log
    def log(self, level: str, message: str) -> None:
        if level not in LEVELS:
            level = "info"
        db.event(level, "plugin", f"[{self.plugin_name}] {str(message)[:400]}")

    # ----------------------------------------------------------------- fs
    def data_path(self, rel: str = "") -> pathlib.Path:
        """Resolve a path inside the plugin's private data dir.
        Absolute paths and traversal ('..') are rejected."""
        if not self.permissions.get("fs"):
            raise PermissionDenied(f"plugin '{self.plugin_name}' has no fs permission")
        base = (config.DATA_DIR / "plugins" / self.plugin_name).resolve()
        base.mkdir(parents=True, exist_ok=True)
        if not rel:
            return base
        candidate = (base / str(rel)).resolve()
        if base not in candidate.parents and candidate != base:
            raise PermissionDenied(f"path {rel!r} escapes the plugin data dir")
        return candidate

    # -------------------------------------------------------------- http
    def http(self, method: str, url: str, *, headers: dict | None = None,
             body: str | bytes | None = None, timeout: float = HTTP_TIMEOUT) -> dict:
        """HTTP call restricted to the hosts declared in permissions.network.
        Never raises: returns {ok, status, text, error}."""
        allowed = self.permissions.get("network") or []
        try:
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
        except ValueError as exc:
            return {"ok": False, "status": 0, "text": "", "error": f"bad url: {exc}"}
        if host not in allowed:
            raise PermissionDenied(
                f"host '{host or '?'}' is not in the network permissions of "
                f"plugin '{self.plugin_name}' (allowed: {allowed or 'none'})")
        try:
            with httpx.Client(timeout=min(max(timeout, 1.0), HTTP_TIMEOUT),
                              follow_redirects=True) as c:
                r = c.request(method.upper(), url, headers=headers or {},
                              content=body if body is not None else None)
            return {"ok": 200 <= r.status_code < 300, "status": r.status_code,
                    "text": r.text[:2000], "error": ""}
        except Exception as exc:  # noqa: BLE001 — network errors are results, not crashes
            return {"ok": False, "status": 0, "text": "", "error": f"{type(exc).__name__}: {exc}"}

    # ------------------------------------------------------------ secrets
    def secret(self, key: str) -> str:
        """Decrypt one of the plugin's declared secrets at call time.
        Values are stored Fernet-encrypted under a plugin-only namespace."""
        if key not in (self.permissions.get("secrets") or []):
            raise PermissionDenied(
                f"secret '{key}' is not declared in plugin.yaml of '{self.plugin_name}'")
        token = db.kv_get(f"plugin_secret:{self.plugin_name}:{key}")
        return crypto.decrypt(token)
