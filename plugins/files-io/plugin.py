# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — files-io: a small, sandboxed scratchpad for the pride.

Drafts between tree steps, prompt libraries, simple CSV handoffs — stored
as plain UTF-8 text inside the plugin's PRIVATE data dir, which the kernel
 jails: data/plugins/files-io/. Every path goes through ctx.data_path()
(AIA Plugin API), which resolves against that base and rejects absolute
paths and any `..` traversal — a tree can never escape the sandbox.

    {"act": "files_write", "params": {"path": "drafts/2026-12-12.md",
                                      "content": "{text}"}}
    {"act": "files_read",  "params": {"path": "drafts/2026-12-12.md"}}
      -> {file.text} carries the content for the next node
    {"act": "files_list",  "params": {"dir": "drafts"}}
      -> {files.entries} = [{"name": "...", "chars": 123, "dir": false}]

Rules: text only (UTF-8), write cap 200 000 chars, read cap 200 000 chars,
list cap 500 entries. No network, no secrets, no deletion (use the panel's
Cleanup for lifecycle management) — the safest possible fs plugin.
"""
import json

CTX = None

MAX_WRITE_CHARS = 200_000
MAX_READ_CHARS = 200_000
MAX_LIST_ENTRIES = 500


def _cfg_ok() -> bool:
    return CTX is not None


def _resolve(params: dict, key: str = "path") -> tuple[str, str]:
    """-> (rel_path, error). Empty rel is an error for file operations."""
    rel = str(params.get(key) or "").strip().strip("/")
    if not rel or rel == ".":
        return "", f"files_io: '{key}' is required (a relative path inside the sandbox)"
    if ".." in rel.split("/"):
        return "", f"files_io: path {rel[:80]!r} is not allowed ('..' is rejected)"
    return rel, ""


def _store(run_ctx: dict, var_name: str, value) -> None:
    try:
        run_ctx.setdefault("vars", {})[var_name] = value
    except Exception:  # noqa: BLE001
        pass


def _to_text(v) -> str:
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False, indent=2)


# --------------------------------------------------------------- actions
def action_files_write(params: dict, run_ctx: dict) -> tuple[bool, str]:
    rel, err = _resolve(params or {})
    if err:
        return False, err
    content = _to_text((params or {}).get("content"))
    append = str((params or {}).get("append") or "").strip().lower() in ("1", "true", "yes", "on")
    if len(content) > MAX_WRITE_CHARS:
        return False, (f"files_write: content too large ({len(content)} > "
                       f"{MAX_WRITE_CHARS} chars)")
    try:
        base = CTX.data_path("")
        p = CTX.data_path(rel)
        if base not in p.parents:  # strictly inside, belt and suspenders
            return False, f"files_write: path {rel[:80]!r} escapes the sandbox"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a" if append else "w", encoding="utf-8") as f:
            f.write(content)
    except PermissionError:  # kernel's PermissionDenied subclasses this
        return False, f"files_write: path {rel[:80]!r} escapes the sandbox"
    except OSError as exc:
        return False, f"files_write: {type(exc).__name__}: {exc}"[:200]
    verb = "appended to" if append else "wrote"
    return True, f"{verb} '{rel}' — {len(content)} chars"


def action_files_read(params: dict, run_ctx: dict) -> tuple[bool, str]:
    rel, err = _resolve(params or {})
    if err:
        return False, err
    try:
        base = CTX.data_path("")
        p = CTX.data_path(rel)
        if base not in p.parents:
            return False, f"files_read: path {rel[:80]!r} escapes the sandbox"
    except PermissionError:  # kernel's PermissionDenied subclasses this
        return False, f"files_read: path {rel[:80]!r} escapes the sandbox"
    if not p.exists() or not p.is_file():
        return False, (f"files_read: '{rel}' does not exist in the sandbox "
                       f"(use files_list to see what is there)")
    try:
        text = p.read_text(encoding="utf-8", errors="replace")[:MAX_READ_CHARS]
    except OSError as exc:
        return False, f"files_read: {type(exc).__name__}: {exc}"[:200]
    var_name = str((params or {}).get("var_name") or "file").strip() or "file"
    _store(run_ctx, var_name, {"path": rel, "chars": len(text), "text": text})
    return True, f"read '{rel}' — {len(text)} chars -> {{{var_name}.text}}"


def action_files_list(params: dict, run_ctx: dict) -> tuple[bool, str]:
    sub = str((params or {}).get("dir") or "").strip().strip("/")
    if ".." in sub.split("/"):
        return False, f"files_list: dir {sub[:80]!r} is not allowed ('..' is rejected)"
    try:
        base = CTX.data_path(sub)
    except PermissionError:  # kernel's PermissionDenied subclasses this
        return False, f"files_list: dir {sub[:80]!r} escapes the sandbox"
    if not base.exists():
        _store(run_ctx, "files", {"dir": sub, "count": 0, "entries": []})
        return True, f"'{sub or '.'}' is empty (nothing stored yet)"
    entries = []
    try:
        for child in sorted(base.iterdir()):
            if child.is_dir():
                entries.append({"name": child.name + "/", "dir": True, "chars": 0})
            elif child.is_file():
                entries.append({"name": child.name, "dir": False,
                                "chars": child.stat().st_size})
            if len(entries) >= MAX_LIST_ENTRIES:
                break
    except OSError as exc:
        return False, f"files_list: {type(exc).__name__}: {exc}"[:200]
    var_name = str((params or {}).get("var_name") or "files").strip() or "files"
    _store(run_ctx, var_name, {"dir": sub, "count": len(entries),
                               "entries": entries})
    names = ", ".join(e["name"] for e in entries[:8])
    more = f" … (+{len(entries) - 8})" if len(entries) > 8 else ""
    return True, (f"{len(entries)} entr(y/ies) in '{sub or '.'}': {names}{more} "
                  f"-> {{{var_name}.entries}}")


def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    try:
        base = ctx.data_path("")
        n = sum(1 for _ in base.rglob("*") if _.is_file())
        ctx.log("info", f"files-io ready — sandbox {base} ({n} file(s) stored)")
    except Exception as exc:  # noqa: BLE001
        ctx.log("warn", f"files-io loaded, sandbox not inspectable: {exc}")


def on_unload(ctx) -> None:
    ctx.log("info", "files-io unloaded")
