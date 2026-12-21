# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — security-audit v1.3 (Plugin API 2.0, default ON).

The flight recorder of the security wave (Wave S2). Vulnerability class:
not an attack itself but the BLINDNESS around attacks — without a journal
there is no way to answer "what did the agent do, who allowed it, which
guard fired" after an incident (and nothing to feed a future
compliance-evidence-chain).

What it does — subscribe and record, decide nothing:

  - Subscribes to the kernel event bus (only events declared in the
    manifest) and appends one JSON line per event into its private data
    dir: data/plugins/security-audit/audit.jsonl.
  - Line shape: {"ts", "seq", "event", "data", "sigil"} — the stable v1
    bus envelope fields plus a per-process sequence number. v1.2 adds the
    TOP-LEVEL `sigil` column (the NULL1 value): when the event carries a
    writer identity (data.sigil or the legacy data.agent_sigil — Temple's
    sigil ecosystem), it is lifted onto the line so NULL1 can be searched,
    filtered and hash-chained without unwrapping `data`. `data` is already
    capped at ~8 KB by the bus, so one line can never blow the disk.
  - `scope` config: `security` (default) records blocked/failed calls,
    approvals, plugin failures and every custom.* finding of the bundled
    security plugins (including the fail-closed wave events: email verdict
    refusals, webhook HMAC refusals, audit rotations, low-disk warnings);
    `all` additionally records started/finished calls and agent messages
    (apply after a plugin reload).
  - Rotation: when audit.jsonl grows past `max_mb` (config, following the
    TARELGO_AUDIT_MAX_MB env var when empty; default 100 MB) it is moved
    into the fs-jailed archive/ directory as audit-<timestamp>.jsonl, a
    fresh file starts, and the oldest rotations are kept forever unless
    `keep_rotations` > 0 — rotated by size, archived, NEVER DELETED by
    default. The disk budget belongs to the OS logrotate config (see
    deploy/ in the main repo), not to silent plugin-side pruning.

Deliberate limits (honest scope for v1.x):
  - Plain JSONL, no cryptographic hash-chaining — tamper-evident evidence
    bundles are the compliance-evidence-chain plugin (Wave S4), not this.
  - The journal records what the bus saw. Decisions that never became
    events (e.g. a hook verdict modified silently) are out of reach here.
  - seq is per-process: after a restart the sequence restarts from zero.
    Timestamps + rotation names keep global ordering unambiguous.
"""
import json
import pathlib
import threading
import time

CTX = None

# The security-scope subset (the manifest declares the superset; the
# subscription list is chosen by the `scope` config at load time).
EVENTS_SECURITY = [
    "llm.call.blocked", "llm.call.failed",
    "tool.call.blocked", "tool.call.failed",
    "approval.requested", "approval.granted", "approval.denied",
    "plugin.failed",
    "custom.security.injection", "custom.dlp.finding",
    "custom.limiter.exceeded",
    # fail-closed wave (v1.1): refusals/warnings from the transports,
    # the webhook hub, the evidence chain and net-doctor's disk sensor
    "custom.email.verdict_rejected_no_code",
    "custom.email.verdict_rejected_bad_code",
    "custom.email.auth_fail",
    "custom.webhook.rejected_no_secret",
    "custom.webhook.rejected_bad_hmac",
    "custom.webhook.hmac_optional",
    "custom.telegram.refused",
    "custom.discord.refused",
    "custom.audit.rotated",
    "custom.disk.low",
    # temple 3.0.0 — every memory mutation lands in the security journal:
    # store/forget/export/import, checksum quarantines, the write-behind
    # sync deliveries and the v3 anti-leak guard trips
    "custom.temple.store",
    "custom.temple.forget",
    "custom.temple.export",
    "custom.temple.import",
    "custom.temple.quarantine",
    "custom.temple.consolidate",
    "custom.temple.sync",
    "custom.temple.leak",
    "custom.temple.sigil",
    # temple 3.1 — refused writes (foreign NULL1 declaration,
    # cross-agent lock): the identity layer's denial signal
    "custom.temple.denied",
    # the log-deck wave (v1.2.1) — every applied log cleanup (tarelgo-logs
    # log_gc / null1-core null1_gc) lands here: the audit trail of what
    # was pruned, by which source, how much
    "custom.logs.pruned",
    # the sandbox wave (kernel 1.3.3): every sandbox spawn, kill, limit
    # breach and fail-closed refusal of a sandbox:true plugin
    "custom.sandbox.spawned", "custom.sandbox.exceeded",
    "custom.sandbox.killed", "custom.sandbox.refused",
    # the per-NULL1 budget wave: null1-core soft alerts and period resets
    "custom.null1.limit_exceeded", "custom.null1.budget_reset",
    # the federation graceful-degradation wave: hub health transitions
    # and revocation signals (fresh -> stale -> unavailable, revoked)
    "federation.stale", "federation.unavailable", "federation.revoked",
    # the nexus wave (v1.3.1): the registry of PRIMARY NULL1 records —
    # every save/delete/insert/reincarnate/claim/sync carries the
    # writer's sigil (top-level column), denials are the anti-spoofing
    # refusals of the registry door
    "custom.nexus.save", "custom.nexus.delete", "custom.nexus.insert",
    "custom.nexus.reincarnate", "custom.nexus.claim",
    "custom.nexus.denied", "custom.nexus.sync",
]
EVENTS_EXTRA = [   # added in `all` scope
    "llm.call.started", "llm.call.finished",
    "tool.call.started", "tool.call.finished",
    "plugin.loaded", "plugin.unloaded",
    "agent.message.received", "agent.message.sent",
]

_ROTATE_CHECK_EVERY = 64   # lines written between size checks


class _Journal:
    """Append-only JSONL writer with size rotation into the archive/ dir.
    One instance per loaded plugin; the file lock serializes appends
    across event-bus threads (handlers run inline in the emitter's
    thread). Rotated files are ARCHIVED, not deleted: keep == 0 (the
    default) keeps every rotation forever."""

    def __init__(self, path: pathlib.Path, max_bytes: int, keep: int):
        self.path = path
        self.max_bytes = max_bytes
        self.keep = max(0, keep)
        self._lock = threading.Lock()
        self._since_check = 0
        self.seq = 0

    def append(self, event: str, data: dict, sigil: str = "") -> None:
        line = json.dumps(
            {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "seq": self.seq, "event": event, "data": data,
             "sigil": sigil},
            ensure_ascii=False, default=str)
        self.seq += 1
        with self._lock:
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                return   # a fallen recorder must never break the emitter
            self._since_check += 1
            if self._since_check >= _ROTATE_CHECK_EVERY:
                self._since_check = 0
                self._rotate_if_big()

    def _rotate_if_big(self) -> None:
        try:
            if not self.path.exists() or \
                    self.path.stat().st_size < self.max_bytes:
                return
            stamp = time.strftime("%Y%m%d-%H%M%S")
            archive = self.path.parent / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            rotated = archive / f"audit-{stamp}.jsonl"
            suffix = 1
            while rotated.exists():   # two rotations in one second:
                suffix += 1           # never overwrite an earlier archive
                rotated = archive / f"audit-{stamp}-{suffix}.jsonl"
            self.path.replace(rotated)
            self._prune()
        except OSError:
            pass   # rotation trouble is logged by the caller's next append

    def _prune(self) -> None:
        """Only when keep > 0 (a deliberate admin cap): delete the oldest
        archived journals. keep == 0 (the default) deletes nothing — the
        disk budget belongs to the OS logrotate config, not to us."""
        if self.keep <= 0:
            return
        base = self.path.parent / "archive"
        rotations = sorted(base.glob("audit-*.jsonl"))
        for old in rotations[:-self.keep] if len(rotations) > self.keep else []:
            try:
                old.unlink()
            except OSError:
                pass


_journal: _Journal | None = None


def _sigil_of(data: dict) -> str:
    """Lift the writer's NULL1 onto the journal line (NULL1 convention:
    the machine field is `sigil`, the value is NULL1-...). Reads the
    v3.1 key `sigil` and the v3.0 legacy key `agent_sigil`. Returns ''
    when the event carries no identity."""
    for key in ("sigil", "agent_sigil"):
        value = str(data.get(key) or "").strip().upper()
        if value:
            return value
    return ""


def _record(envelope: dict) -> None:
    """The one handler subscribed for every event: append, never decide,
    never raise (the bus would just log it, but a recorder crashing on
    every line is useless)."""
    try:
        data = envelope.get("data") or {}
        _journal.append(str(envelope.get("event", "?")), data,
                        sigil=_sigil_of(data))
    except Exception:  # noqa: BLE001 — the recorder must stay invisible
        pass


def on_load(ctx):
    global CTX, _journal
    CTX = ctx
    scope_raw = ""
    try:
        scope_raw = (ctx.config("scope") or "").strip().lower()
    except Exception:  # noqa: BLE001 — config trouble falls back to security
        scope_raw = ""
    scope = scope_raw if scope_raw in ("security", "all") else "security"
    # max_mb follows the explicit config value, then TARELGO_AUDIT_MAX_MB,
    # then the built-in default (100 MB — the audit-wave threshold)
    raw_mb = ""
    try:
        raw_mb = (ctx.config("max_mb") or "").strip()
    except Exception:  # noqa: BLE001
        raw_mb = ""
    if not raw_mb:
        import os
        raw_mb = (os.environ.get("TARELGO_AUDIT_MAX_MB") or "").strip()
    try:
        max_mb = max(1, int(float(raw_mb or 100)))
    except (TypeError, ValueError):
        max_mb = 100
    try:
        keep = max(0, int(float(ctx.config("keep_rotations") or 0)))
    except (TypeError, ValueError):
        keep = 0
    try:
        path = ctx.data_path("audit.jsonl")
    except Exception:  # noqa: BLE001 — no fs permission: stay loud but alive
        ctx.log("error", "security-audit has no fs permission — "
                         "the journal cannot be written")
        return
    _journal = _Journal(path, max_mb * 1024 * 1024, keep)
    try:
        path.touch(exist_ok=True)   # the journal exists from the first load
    except OSError:
        pass
    subscribed = 0
    for name in EVENTS_SECURITY + (EVENTS_EXTRA if scope == "all" else []):
        if ctx.on_event(name, _record):
            subscribed += 1
    ctx.log("info", f"security-audit active — journal {path} "
                    f"(scope {scope}, {subscribed} events, "
                    f"rotate at {max_mb} MB, "
                    f"archives {'never deleted' if keep == 0 else f'keep {keep}'})")


def on_unload(ctx):
    global CTX, _journal
    CTX = None
    _journal = None
    ctx.log("info", "security-audit unloaded — the journal is closed")
