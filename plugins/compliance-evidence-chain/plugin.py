# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — compliance-evidence-chain v1.1 (Plugin API 2.0, S4).

The part2 spec (2.1): security-audit answers "what happened"; the
regulator asks "PROVE nothing was edited afterwards". This plugin keeps
the tamper-evident twin journal:

    {"ts", "seq", "kind", "data", "prev_hash", "hash"}

    hash = SHA-256(prev_hash + sha256(canonical body))

Every tool call (started + finished/failed verdict) and every LLM call
rides the four decision hooks (the plugin observes and always allows —
fail-open: evidence must never delay or block real traffic; the hooks
run on the shared plugin pool with the standard timeout, and the journal
append is a single JSONL write).

Rotation (v1.1): the active journal is rotated BY SIZE — the threshold
is the `max_mb` config, which follows the TARELGO_AUDIT_MAX_MB env var
(default 100 MB). When the active file outgrows the threshold it moves
into the fs-jailed `archive/` directory as `evidence-<date>.jsonl`, a
fresh active file starts, and the chain continues across the rotation:
the first line of the new file is an explicit `audit.rotation` marker
whose prev_hash is the hash of the last line of the archived file —
nothing is silently cut. ARCHIVES ARE NEVER DELETED by default
(`keep_rotations` may cap them deliberately; 0 = keep everything).
"Rotated by size, archived, never deleted by default" — the disk answer
is the kernel-level logrotate config (see deploy/), not silent pruning.

Offline verification: `evidence_verify` re-walks EVERY line — archived
files first (name-sorted, oldest first), then the active file — and
either pronounces the chain intact (reporting the head hash) or names
the exact seq where the chain breaks; a deleted or edited line is a red
flag with a line number. `evidence_bundle` exports the last N lines +
chain head as one JSON bundle an auditor can verify without this kernel.
`evidence_size` reports journal + archive footprint for the weekly
patrol (wire it to Telegram through notify_send). Each entry can carry
its coarse OWASP Agentic Top 10 slot.

This plugin records but never decides: it is fail-open by nature, and
its hooks always answer allow without touching the payload.
"""
import hashlib
import json
import os
import time

CTX = None
_FILE = "evidence.jsonl"
_ARCHIVE_DIR = "archive"
_state = {"seq": 0, "prev": ""}

OWASP = {
    "tool.block": "LLM05", "tool.halt": "LLM05", "tool.flag": "LLM05",
    "tool.call": "LLM05", "tool.finish": "LLM05", "tool.fail": "LLM05",
    "llm.call": "LLM01", "llm.finish": "LLM02", "llm.block": "LLM07",
    "approval": "LLM06",
}


def _cfg(key: str, default: str) -> str:
    try:
        value = CTX.config(key) if CTX else ""
        return value.strip() or default
    except Exception:  # noqa: BLE001
        return default


def _max_mb() -> int:
    """Rotation threshold, MB. Resolution: explicit `max_mb` config value
    -> TARELGO_AUDIT_MAX_MB env var -> built-in default 100 (empty config
    means 'follow the env var or the default' — one knob for the whole
    audit wave)."""
    raw = _cfg("max_mb", "")
    if not raw:
        raw = (os.environ.get("TARELGO_AUDIT_MAX_MB") or "").strip()
    if not raw:
        raw = "100"
    try:
        return max(1, min(1000, int(raw)))
    except (TypeError, ValueError):
        return 100


def _keep_rotations() -> int:
    """How many archive files to keep. 0 (the default) = never delete:
    rotated journals are archived, not pruned. A positive value is a
    deliberate admin decision to bound the archive."""
    raw = _cfg("keep_rotations", "")
    if not raw:
        raw = (os.environ.get("TARELGO_AUDIT_KEEP") or "").strip()
    try:
        return max(0, min(1000, int(raw)))
    except (TypeError, ValueError):
        return 0


def _owasp_on() -> bool:
    return _cfg("owasp_map", "1") != "0"


def _body_hash(body: dict) -> str:
    canonical = json.dumps(body, sort_keys=True, ensure_ascii=False,
                           default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _write_line(line: str) -> None:
    path = CTX.data_path(_FILE)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


def _rotate_if_big() -> None:
    """Size rotation: move the active journal into the fs-jailed archive/
    dir as evidence-<date>.jsonl (never deleted by default) and start a
    fresh file with an explicit audit.rotation marker so the chain is
    provably continuous. Caller holds _seq_lock."""
    import pathlib as _pl
    path = CTX.data_path(_FILE)
    if not path.exists() or path.stat().st_size <= _max_mb() * 1_000_000:
        return
    archive = CTX.data_path(_ARCHIVE_DIR)
    archive.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    # The zero-padded suffix is ALWAYS present: two rotations may happen
    # within one second, and name-sorting must stay chronological
    # ('-001' sorts before '-002'; a bare '.jsonl' would not).
    counter = 1
    while True:
        dest = _pl.Path(archive) / f"evidence-{stamp}-{counter:03d}.jsonl"
        if not dest.exists():
            break
        counter += 1
    path.rename(dest)
    _prune_archive()
    # chain continuation marker: the first line of the fresh file links
    # to the last line of the archived one (prev_hash carried over)
    marker = {"ts": time.time(), "kind": "audit.rotation",
              "data": {"archived": dest.name,
                       "reason": f"size > {_max_mb()} MB",
                       "prev_head": _state["prev"][:16]}}
    if _owasp_on():
        marker["owasp"] = ""
    _state["seq"] += 1
    marker["seq"] = _state["seq"]
    marker["prev_hash"] = _state["prev"]
    marker["hash"] = hashlib.sha256(
        (_state["prev"] + _body_hash(marker)).encode("utf-8")).hexdigest()
    _state["prev"] = marker["hash"]
    _write_line(json.dumps(marker, ensure_ascii=False, default=str))
    try:
        CTX.event_emit("custom.audit.rotated",
                       {"plugin": "compliance-evidence-chain",
                        "archived": dest.name, "max_mb": _max_mb()})
    except Exception:  # noqa: BLE001 — evidence never breaks traffic
        pass


def _prune_archive() -> None:
    """Only when keep_rotations > 0 (an explicit admin decision): delete
    the OLDEST archive files beyond the cap. Default 0 keeps everything."""
    keep = _keep_rotations()
    if keep <= 0:
        return
    archive = CTX.data_path(_ARCHIVE_DIR)
    files = sorted((archive).glob("evidence-*.jsonl"))
    for old in files[:-keep] if len(files) > keep else []:
        try:
            old.unlink()
        except OSError:
            pass


def _append(kind: str, data: dict) -> None:
    """One hash-chained line. Single-threaded by design: the hooks run
    on the shared plugin worker pool, so appends serialize there; the
    lock guards the rare admin-action appends."""
    try:
        body = {"ts": time.time(), "kind": kind, "data": data}
        if _owasp_on():
            body["owasp"] = next((v for k, v in OWASP.items()
                                  if kind.startswith(k)), "")
        line_no_lock = None
        with _seq_lock:
            # rotate BEFORE linking this record: the fresh file starts
            # with the audit.rotation marker, the record links to it
            _rotate_if_big()
            _state["seq"] += 1
            body["seq"] = _state["seq"]
            body["prev_hash"] = _state["prev"]
            body["hash"] = hashlib.sha256(
                (_state["prev"] + _body_hash(body)).encode("utf-8")
            ).hexdigest()
            _state["prev"] = body["hash"]
            line_no_lock = json.dumps(body, ensure_ascii=False,
                                      default=str)
        _write_line(line_no_lock)
    except Exception:  # noqa: BLE001 — evidence never breaks traffic
        pass


import threading  # noqa: E402
_seq_lock = threading.Lock()


def _restore_seq() -> None:
    """After a restart the chain continues: walk the journal tail and
    restore seq + prev_hash."""
    try:
        path = CTX.data_path(_FILE)
        if not path.exists():
            return
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 200_000))
            tail = fh.read().decode("utf-8", "replace").splitlines()
        for line in reversed(tail):
            try:
                rec = json.loads(line)
                _state["seq"] = int(rec.get("seq", 0))
                _state["prev"] = str(rec.get("hash", ""))
                return
            except ValueError:
                continue
    except Exception:  # noqa: BLE001
        pass


# ----------------------------------------------------------------- hooks
def before_tool_call(payload: dict) -> dict:
    _append("tool.call", {"action": str(payload.get("action") or ""),
                          "params_keys": sorted(
                              (payload.get("params") or {}).keys()),
                          "agent": (payload.get("meta") or {})
                          .get("agent_name", ""),
                          "run_id": (payload.get("meta") or {})
                          .get("run_id")})
    return {"verdict": "allow"}


def after_tool_call(payload: dict) -> dict:
    verdict = "tool.finish" if payload.get("ok") else "tool.fail"
    _append(verdict, {"action": str(payload.get("action") or ""),
                      "ok": bool(payload.get("ok")),
                      "detail": str(payload.get("detail") or "")[:160],
                      "agent": (payload.get("meta") or {})
                      .get("agent_name", "")})
    return {"verdict": "allow"}


def before_llm_call(payload: dict) -> dict:
    meta = payload.get("meta") or {}
    _append("llm.call", {"prompt_len": len(str(payload.get("prompt") or "")),
                         "untrusted": len(payload.get("untrusted") or []),
                         "source": meta.get("source", ""),
                         "agent": meta.get("agent_name", ""),
                         "run_id": meta.get("run_id")})
    return {"verdict": "allow"}


def after_llm_call(payload: dict) -> dict:
    meta = payload.get("meta") or {}
    _append("llm.finish", {"text_len": len(str(payload.get("text") or "")),
                           "source": meta.get("source", ""),
                           "agent": meta.get("agent_name", "")})
    return {"verdict": "allow"}


# ------------------------------------------------------------------ hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    _restore_seq()
    ctx.log("info", f"compliance-evidence-chain loaded — journal seq "
                    f"resumes at {_state['seq']}, rotate at "
                    f"{_max_mb()} MB (TARELGO_AUDIT_MAX_MB or default), "
                    f"archives kept: {'all' if _keep_rotations() == 0 else _keep_rotations()}")


def on_unload(ctx) -> None:
    ctx.log("info", "compliance-evidence-chain unloaded")


# --------------------------------------------------------------- actions
def _archive_files() -> list:
    """Archived journals, oldest first (names carry date+time stamps)."""
    try:
        archive = CTX.data_path(_ARCHIVE_DIR)
        return sorted(archive.glob("evidence-*.jsonl"))
    except Exception:  # noqa: BLE001
        return []


def _journal_files() -> list:
    return _archive_files() + [CTX.data_path(_FILE)]


def _read_records(path) -> list[dict]:
    out = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    except (OSError, FileNotFoundError):
        pass
    return out


def _journal_lines() -> list[dict]:
    """All chain lines, OLDEST first: every archive, then the active
    file — the order `evidence_verify` walks."""
    lines: list[dict] = []
    for path in _journal_files():
        lines.extend(_read_records(path))
    return lines


def action_evidence_verify(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Re-walk the WHOLE chain — archived files first, then the active
    journal. Rotation is transparent: the audit.rotation marker's
    prev_hash must equal the last archived line's hash, and any gap is
    reported as a break with its seq."""
    lines = _journal_lines()
    prev = ""
    broken_at = None
    for rec in lines:
        expect = hashlib.sha256(
            (prev + _body_hash({k: v for k, v in rec.items()
                                if k not in ("hash",)})).encode("utf-8")
        ).hexdigest()
        if rec.get("hash") != expect or rec.get("prev_hash") != prev:
            broken_at = rec.get("seq")
            break
        prev = rec.get("hash", "")
    facts = run_ctx.setdefault("facts", {})
    archives = len(_archive_files())
    result = {"lines": len(lines), "archives": archives, "head": prev or "",
              "broken_at": broken_at,
              "verdict": "intact" if broken_at is None else "BROKEN"}
    facts["evidence"] = result
    if CTX is not None:
        CTX.log("info" if broken_at is None else "error",
                f"evidence_verify: {result['verdict']} "
                f"({len(lines)} lines across {archives + 1} file(s), "
                f"head {prev[:12]})")
    return broken_at is None, (f"chain {result['verdict']}: {len(lines)} "
                               f"lines in {archives + 1} file(s) "
                               f"({archives} archived), head {prev[:16]}"
                               + (f", broke at seq {broken_at}"
                                  if broken_at is not None else ""))


def action_evidence_bundle(params: dict, run_ctx: dict) -> tuple[bool, str]:
    try:
        count = max(1, min(10_000, int(params.get("lines") or 200)))
    except (TypeError, ValueError):
        count = 200
    lines = _journal_lines()[-count:]
    bundle = {"exported": time.time(), "count": len(lines),
              "head": (lines[-1].get("hash") if lines else ""),
              "lines": lines}
    path = CTX.data_path("evidence_bundle.json")
    path.write_text(json.dumps(bundle, ensure_ascii=False, default=str),
                    encoding="utf-8")
    facts = run_ctx.setdefault("facts", {})
    facts["evidence_bundle"] = {"file": "evidence_bundle.json",
                                "count": len(lines),
                                "head": bundle["head"][:16]}
    return True, (f"bundle of {len(lines)} lines exported "
                  f"(head {bundle['head'][:16]})")


def action_evidence_size(params: dict, run_ctx: dict) -> tuple[bool, str]:
    """Journal + archive footprint in one compact text — built for the
    weekly audit patrol: schedule a tree that calls this and pipes the
    text into notify_send / telegram_send. Never deletes anything."""
    rows = []
    total = 0
    for path in _journal_files():
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        total += size
        name = path.name
        rows.append((name, size))
    mb = total / 1_000_000
    threshold = _max_mb()
    lines = [f"evidence journal footprint — {time.strftime('%Y-%m-%d %H:%M')}",
             f"rotate threshold: {threshold} MB, archives kept: "
             + ("all (never deleted)" if _keep_rotations() == 0
                else str(_keep_rotations()))]
    for name, size in rows:
        lines.append(f"  {name}: {size / 1_000_000:.2f} MB")
    lines.append(f"  TOTAL: {mb:.2f} MB across {len(rows)} file(s)")
    text = "\n".join(lines)
    facts = run_ctx.setdefault("facts", {})
    facts["evidence_size"] = {"total_mb": round(mb, 2),
                              "threshold_mb": threshold,
                              "files": len(rows), "total_bytes": total}
    if CTX is not None:
        CTX.log("info", f"evidence_size: {mb:.2f} MB / threshold "
                        f"{threshold} MB")
    return True, text
