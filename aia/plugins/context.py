"""TarelGo AIA — the capability-scoped context handed to plugins.

A PluginContext is the ONLY supported way for a plugin to touch the world:

  ctx.log(level, message)          -> event bell (info|warn|error)
  ctx.data_path(rel)               -> jailed path inside data/plugins/<name>/
  ctx.http(method, url, ...)       -> HTTP restricted to declared network hosts
  ctx.secret(key)                  -> decrypted ONLY at call time, declared keys
  ctx.config(key)                  -> admin-editable setting from the Plugins page
  ctx.approvals_pending()          -> HITL transport: list pending approvals
  ctx.approval_resolve(id, ok, by) -> HITL transport: apply a human verdict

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
HTTP_MAX_TEXT = 20_000  # response cap: bounded memory, still room for real APIs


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
                    "text": r.text[:HTTP_MAX_TEXT], "error": ""}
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

    # ------------------------------------------------------------- config
    def config(self, key: str) -> str:
        """Read one of the plugin's declared config keys. Values are plain
        (non-secret) settings edited by the admin on the Plugins page;
        secrets must use ctx.secret() instead."""
        declared = {c["key"]: c for c in (self.permissions.get("config") or [])}
        if key not in declared:
            raise PermissionDenied(
                f"config key '{key}' is not declared in plugin.yaml of '{self.plugin_name}'")
        return db.kv_get(f"plugin_config:{self.plugin_name}:{key}",
                         declared[key].get("default", ""))

    # ------------------------------------------------- approvals transport
    def approvals_pending(self) -> list[dict]:
        """HITL transport capability: every pending human verdict.
        Requires permissions.approvals: true in plugin.yaml."""
        if not self.permissions.get("approvals"):
            raise PermissionDenied(
                f"plugin '{self.plugin_name}' has no approvals permission")
        rows = db.q(
            "SELECT a.id, a.run_id, a.task_id, a.agent_id, a.prompt, "
            "a.created_at, a.expires_at, ag.name AS agent_name "
            "FROM approvals a LEFT JOIN agents ag ON ag.id = a.agent_id "
            "WHERE a.status='pending' ORDER BY a.id")
        return [dict(r) for r in rows]

    def approval_resolve(self, approval_id: int, approved: bool,
                         by: str = "") -> tuple[bool, str]:
        """HITL transport capability: apply one human verdict. The kernel
        owns the approval record; the verdict is attributed to `by`
        (e.g. 'telegram:12345'). Targeted by approval id, so a stale verdict
        for an already-resolved approval can never hit a NEW pending one."""
        if not self.permissions.get("approvals"):
            raise PermissionDenied(
                f"plugin '{self.plugin_name}' has no approvals permission")
        try:
            approval_id = int(approval_id)
        except (TypeError, ValueError):
            return False, "bad approval id"
        ap = db.one("SELECT id, run_id FROM approvals WHERE id=?", [approval_id])
        if not ap:
            return False, f"approval #{approval_id} not found"
        from ..engine import runner  # local import: no plugin can force a cycle
        return runner.resume_run(
            ap["run_id"], bool(approved),
            verdict_by=(by or f"plugin:{self.plugin_name}")[:80],
            approval_id=approval_id)
