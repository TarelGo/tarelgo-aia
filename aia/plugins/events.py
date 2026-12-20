"""TarelGo AIA — Plugin API 2.0: the kernel event bus.

The kernel EMITS events; plugins SUBSCRIBE through their PluginContext
(ctx.on_event). A subscription is only accepted for an event the plugin's
manifest declares in `events:` — the manifest stays the single auditable
source of what a plugin listens to.

Design rules (frozen in v0.6.0):

- Events are fire-and-forget observations: the kernel emits them whether or
  not anybody listens, and an emitter NEVER waits on meaningful work.
- Subscribers run INLINE in the emitter's thread with crash isolation: a
  raising handler is logged and skipped, never propagated. Handlers must be
  fast; anything slow should queue internally. This keeps the bus free of
  the worker-pool deadlock a hook->event->hook cycle would create.
- The envelope is stable and versioned:
      {"v": 1, "event": <name>, "ts": <iso8601>, "data": {...}}
- `data` is capped (AIA security budget: 8 KB of serialized JSON) — oversized
  payloads are truncated with a "…truncated" marker instead of dropped.

Kernel-emitted catalogue (v0.6.0):
  llm.call.started / llm.call.finished / llm.call.failed / llm.call.blocked
  tool.call.started / tool.call.finished / tool.call.failed / tool.call.blocked
  approval.requested / approval.granted / approval.denied
  plugin.loaded / plugin.unloaded / plugin.failed
  agent.message.received / agent.message.sent
  memory.write / memory.read / rag.index.write / rag.query   (reserved:
      no kernel emitters yet — the constants exist so manifests can declare
      subscriptions ahead of the subsystems that will emit them)
  federation.stale / federation.unavailable / federation.revoked
      (kernel 1.3.3: the hub client's graceful-degradation transitions)

Plugins may additionally emit namespaced events of their own via
ctx.event_emit, under the "custom." prefix (e.g. "custom.security.injection").
"""
import json
import threading
from datetime import datetime

from .. import config, db

ENVELOPE_VERSION = 1
DATA_CAP_BYTES = 8 * 1024

KERNEL_EVENTS = {
    "llm.call.started", "llm.call.finished", "llm.call.failed", "llm.call.blocked",
    "tool.call.started", "tool.call.finished", "tool.call.failed", "tool.call.blocked",
    "approval.requested", "approval.granted", "approval.denied",
    "plugin.loaded", "plugin.unloaded", "plugin.failed",
    "agent.message.received", "agent.message.sent",
    "memory.write", "memory.read",
    "rag.index.write", "rag.query",
    # Kernel 1.3.3 (federation graceful degradation): the hub client's
    # health transitions and revocation signals — auditable by the pack.
    "federation.stale", "federation.unavailable", "federation.revoked",
}

_lock = threading.RLock()
_subs: dict[str, list[tuple[str, object]]] = {}   # event -> [(plugin, fn), ...]


def is_valid_event_name(name: str) -> bool:
    """A manifest may subscribe to a known kernel event or to a namespaced
    custom one ('custom.'). Everything else is rejected at parse time."""
    return name in KERNEL_EVENTS or str(name).startswith("custom.")


def subscribe(plugin: str, event: str, fn) -> bool:
    """Register one handler for one event. Called by PluginContext.on_event
    (which already validated the manifest declaration). Duplicate
    (plugin, event, fn) triples are ignored."""
    if not callable(fn):
        return False
    with _lock:
        lst = _subs.setdefault(event, [])
        if any(p == plugin and f is fn for p, f in lst):
            return True
        lst.append((plugin, fn))
    return True


def unsubscribe_plugin(plugin: str) -> None:
    """Drop every subscription of one plugin (kernel-side, on unload)."""
    with _lock:
        for event in list(_subs):
            _subs[event] = [(p, f) for p, f in _subs[event] if p != plugin]
            if not _subs[event]:
                del _subs[event]


def _cap(data) -> dict:
    """Bound the event payload: serialize, and truncate the string value that
    broke the cap. A handler can never blow the kernel's memory."""
    if not isinstance(data, dict):
        data = {"value": data}
    try:
        raw = json.dumps(data, default=str)
        if len(raw.encode()) <= DATA_CAP_BYTES:
            return data
    except (TypeError, ValueError):
        return {"error": "unserializable event data"}
    for key, value in data.items():
        if isinstance(value, str) and len(value) > 512:
            data[key] = value[:512] + "…truncated"
    return data


def emit(event: str, data: dict | None = None) -> int:
    """Emit one event. Returns the number of handlers that ran. Never raises:
    an event is an observation, and the emitter's work must always go on."""
    payload = {
        "v": ENVELOPE_VERSION,
        "event": event,
        "ts": datetime.now().isoformat(timespec="seconds"),
        "data": _cap(dict(data or {})),
    }
    with _lock:
        handlers = list(_subs.get(event, []))
    ran = 0
    for plugin, fn in handlers:
        try:
            fn(payload)
            ran += 1
        except Exception as exc:  # noqa: BLE001 — subscriber bugs never spread
            db.event("warn", "events",
                     f"event '{event}' handler of '{plugin}' crashed: "
                     f"{type(exc).__name__}: {str(exc)[:150]}")
    return ran


def subscriptions() -> dict[str, list[str]]:
    """Read-only view for the Plugins page: event -> plugin names."""
    with _lock:
        return {e: sorted({p for p, _ in lst}) for e, lst in sorted(_subs.items())}
