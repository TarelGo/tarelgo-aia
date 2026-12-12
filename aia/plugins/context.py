"""TarelGo AIA — the capability-scoped context handed to plugins.

A PluginContext is the ONLY supported way for a plugin to touch the world:

  ctx.log(level, message)          -> event bell (info|warn|error)
  ctx.data_path(rel)               -> jailed path inside data/plugins/<name>/
  ctx.http(method, url, ...)       -> HTTP restricted to declared network hosts
  ctx.secret(key)                  -> decrypted ONLY at call time, declared keys
  ctx.config(key)                  -> admin-editable setting from the Plugins page
  ctx.approvals_pending()          -> HITL transport: list pending approvals
  ctx.approval_resolve(id, ok, by) -> HITL transport: apply a human verdict
  ctx.tasks_submit(agent, name, tree) -> API 1.3: create a REAL kernel task
                                      and start its run (permissions.tasks)
  ctx.tasks_status(task_id, n)     -> API 1.3: last runs of one task (tasks)
  ctx.pride_list()                 -> API 1.3: the pride roster (pride)

Every capability is checked against the plugin's declared permissions from
plugin.yaml. Python cannot sandbox arbitrary code inside a process, so the
permissions gate the provided capabilities and make misuse loud and
auditable — they are not a security boundary against deliberately hostile
code. Rule of thumb, same as the whole ecosystem: install only plugins you
have read or trust. Review plugin.yaml before enabling anything.
"""
import json
import pathlib
import threading
from datetime import date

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

    # ------------------------------------------------- tasks + pride (1.3)
    def tasks_submit(self, agent_id, name: str, tree: dict,
                     priority: int = 0) -> tuple[bool, str]:
        """Plugin API 1.3 task hook: create a REAL task row in the kernel
        and start its run in a kernel-owned thread (the same fire-and-forget
        pattern the grazing scheduler uses). The kernel owns every guard:
        the agent must exist and be active, the tree passes the standard
        validator (depth/action fuses included), the task name is capped
        and submissions are capped per plugin per day (AIA_PLUGIN_TASKS_PER
        _DAY). Quotas, the kill switch and HITL pauses inside the tree all
        stay exactly where they are — this hook only opens the same door
        the admin's own "Run" button uses. Requires permissions.tasks.
        Returns (ok, detail)."""
        if not self.permissions.get("tasks"):
            raise PermissionDenied(
                f"plugin '{self.plugin_name}' has no tasks permission")
        agent = db.one("SELECT id, name, status FROM agents WHERE id=?",
                       [agent_id])
        if not agent:
            return False, f"agent #{agent_id} not found"
        if agent["status"] != "active":
            return False, f"agent '{agent['name']}' is {agent['status']} — not running"
        name = str(name or "").strip()[:config.PLUGIN_TASK_NAME_CAP]
        if not name:
            return False, "task name is required"
        from ..engine import tree as tree_mod  # local import, like runner above
        if not isinstance(tree, dict):
            return False, "tree must be a JSON object"
        try:
            tree_mod.validate(tree)
        except (ValueError, tree_mod.TreeError) as exc:
            return False, f"invalid action tree: {str(exc)[:200]}"
        try:
            priority = max(0, min(99, int(priority or 0)))
        except (TypeError, ValueError):
            priority = 0
        cap_key = (f"plugin_tasks:{self.plugin_name}:"
                   f"{date.today():%Y-%m-%d}")
        used = int(db.kv_get(cap_key) or 0)
        if used >= config.PLUGIN_TASKS_PER_DAY:
            return False, (f"daily task cap reached for plugin "
                           f"'{self.plugin_name}' ({used}/{config.PLUGIN_TASKS_PER_DAY})")
        task_id = db.ex(
            "INSERT INTO tasks(agent_id,binding_id,template_id,name,tree,priority) "
            "VALUES(?,?,?,?,?,?)",
            [int(agent["id"]), None, None, name, json.dumps(tree), priority])
        db.kv_set(cap_key, str(used + 1))
        db.event("info", "plugin",
                 f"plugin '{self.plugin_name}' submitted task #{task_id} "
                 f"'{name}' for agent '{agent['name']}' — run starting")
        threading.Thread(
            target=self._run_task, args=(task_id,), daemon=True,
            name=f"aia-plugin-task-{task_id}").start()
        return True, (f"task #{task_id} '{name}' accepted for agent "
                      f"'{agent['name']}' — run started")

    def _run_task(self, task_id: int) -> None:
        """Kernel-owned worker: run one submitted task, swallow everything
        (the run itself records its outcome; this thread only carries it)."""
        try:
            from ..engine import runner
            runner.execute_task(task_id, mode="run")
        except Exception as exc:  # noqa: BLE001 — the run row keeps the truth
            db.event("error", "plugin",
                     f"plugin task run #{task_id} crashed: "
                     f"{type(exc).__name__}: {exc}"[:300])

    def tasks_status(self, task_id, limit: int = 5) -> dict:
        """Plugin API 1.3 task hook: the last runs of one task (id, mode,
        status, timing) so a remote host can poll what happened to the work
        it submitted. Requires permissions.tasks."""
        if not self.permissions.get("tasks"):
            raise PermissionDenied(
                f"plugin '{self.plugin_name}' has no tasks permission")
        try:
            task_id = int(task_id)
            limit = max(1, min(20, int(limit or 5)))
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad task id"}
        task = db.one("SELECT id, name, agent_id, status FROM tasks WHERE id=?",
                      [task_id])
        if not task:
            return {"ok": False, "error": f"task #{task_id} not found"}
        runs = [dict(r) for r in db.q(
            "SELECT id, mode, status, started_at, finished_at, error "
            "FROM runs WHERE task_id=? ORDER BY id DESC LIMIT ?",
            [task_id, limit])]
        return {"ok": True, "task": dict(task), "runs": runs}

    def pride_list(self) -> list[dict]:
        """Plugin API 1.3 pride hook: the roster — every agent with breed,
        status, tags and its active task count. Read-only; requires
        permissions.pride."""
        if not self.permissions.get("pride"):
            raise PermissionDenied(
                f"plugin '{self.plugin_name}' has no pride permission")
        rows = db.q(
            "SELECT a.id, a.name, a.breed, a.status, a.tags, "
            "(SELECT COUNT(*) FROM tasks t WHERE t.agent_id=a.id AND "
            "t.status='active') AS active_tasks "
            "FROM agents a ORDER BY a.name")
        return [dict(r) for r in rows]
