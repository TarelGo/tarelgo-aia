# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — plugin-supply-chain-guard v1.0 (Plugin API 2.0, S4).

The part1 spec (2.2): a malicious or compromised plugin is the vector
the whole permission model cannot see — it runs INSIDE the process with
the permissions it declared. The guard's job is to make the supply
chain observable and any change LOUD:

  - fingerprint: SHA-256 over plugin.yaml + the entry file of every
    loaded plugin, pinned at first sight (hashes.json in the fs jail);
  - drift: on every plugin.loaded event the fingerprint is re-checked —
    a change between restarts (someone swapped the plugin.py on disk)
    fires custom.supplychain.changed and an error-level bell entry
    (error level in `strict`, warn in `watch`);
  - permission review: the manifest's declared permissions are checked
    against the risky-combos table (network+secrets, fs+network,
    tasks+network, ingest without approvals transport) — the finding is
    emitted once per plugin per load, structured for security-audit;
  - supply_repin: the admin's deliberate "I reviewed this drift"
    action — re-pins the current fingerprints (accept-after-review).

The kernel owns loading; the guard cannot and does not un-load
anything. It observes the plugins dir + the bus and makes the supply
chain legible. No network, no threads, bounded state.
"""
import hashlib
import json
import time
from pathlib import Path

from aia import config as kernel_config  # kernel-internal import: reads PLUGINS_DIR only

CTX = None
_FILE = "hashes.json"

RISKY_COMBOS = [
    (lambda p: p.get("network") and p.get("secrets"),
     "network+secrets: a plugin that calls the internet AND holds keys "
     "can exfiltrate them"),
    (lambda p: p.get("fs") and p.get("network"),
     "fs+network: a plugin that reads local files AND calls the "
     "internet can move data out"),
    (lambda p: p.get("tasks") and p.get("network"),
     "tasks+network: a remote caller can steer kernel task creation"),
    (lambda p: p.get("ingest") and not p.get("approvals"),
     "ingest without approvals: public webhook door without a HITL "
     "transport context — check the ingest caps"),
]


def _mode() -> str:
    try:
        return "strict" if (CTX.config("mode") or "").strip() == "strict" \
            else "watch"
    except Exception:  # noqa: BLE001
        return "watch"


def _extra_dirs() -> list[str]:
    try:
        raw = (CTX.config("watch_dirs") or "").strip()
    except Exception:  # noqa: BLE001
        raw = ""
    return [d.strip() for d in raw.split(",") if d.strip()][:16]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprint_one(plugin_dir: Path) -> dict | None:
    try:
        manifest = plugin_dir / "plugin.yaml"
        if not manifest.exists():
            return None
        import yaml
        spec = yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}
        entry = str(spec.get("entry") or "plugin.py")
        entry_path = plugin_dir / entry
        fp = {
            "manifest": _sha256(manifest.read_bytes()),
            "entry": _sha256(entry_path.read_bytes())
            if entry_path.exists() else "",
            "entry_name": entry,
            "version": str(spec.get("version") or ""),
            "permissions": spec.get("permissions") or {},
        }
        return fp
    except Exception:  # noqa: BLE001 — a broken fingerprint is not a crash
        return None


def _load_pins() -> dict:
    try:
        path = CTX.data_path(_FILE)
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:  # noqa: BLE001
        pass
    return {}


def _save_pins(pins: dict) -> None:
    try:
        path = CTX.data_path(_FILE)
        path.write_text(json.dumps(pins, ensure_ascii=False, indent=1,
                                   sort_keys=True), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _scan_now() -> dict:
    """Current fingerprints: loaded plugins dir + admin extra dirs."""
    pins = {}
    base = Path(kernel_config.PLUGINS_DIR)
    dirs = [d for d in base.iterdir() if d.is_dir()] if base.exists() else []
    for extra in _extra_dirs():
        candidate = base / extra
        if candidate.is_dir():
            dirs.append(candidate)
    for d in sorted(dirs)[:64]:
        fp = _fingerprint_one(d)
        if fp:
            pins[d.name] = fp
    return pins


def _review(name: str, permissions: dict) -> list[str]:
    findings = []
    for check_fn, label in RISKY_COMBOS:
        try:
            if check_fn(permissions):
                findings.append(label)
        except Exception:  # noqa: BLE001
            continue
    return findings


def _check(name: str) -> None:
    """One plugin's drift + review pass, emitted to the bus and bell."""
    pins = _load_pins()
    current = _scan_now()
    fp = current.get(name)
    if not fp:
        return
    old = pins.get(name)
    if old and (old.get("manifest") != fp["manifest"]
                or old.get("entry") != fp["entry"]):
        strict = _mode() == "strict"
        payload = {"plugin": name, "was": {"manifest": old.get("manifest"),
                                           "version": old.get("version")},
                   "now": {"manifest": fp["manifest"],
                           "version": fp["version"]},
                   "level": "error" if strict else "warn"}
        try:
            CTX.event_emit("custom.supplychain.changed", payload)
        except Exception:  # noqa: BLE001
            pass
        CTX.log("error" if strict else "warn",
                f"supply-chain DRIFT: plugin '{name}' changed on disk "
                f"({old.get('version')} -> {fp['version']}) — repin with "
                f"supply_repin after review")
    if not old:
        pins[name] = fp
        _save_pins(pins)
    findings = _review(name, fp.get("permissions") or {})
    if findings:
        try:
            CTX.event_emit("custom.supplychain.review",
                           {"plugin": name, "findings": findings})
        except Exception:  # noqa: BLE001
            pass
        CTX.log("warn", f"supply-chain review of '{name}': "
                        f"{'; '.join(findings)[:200]}")


def _on_plugin_loaded(data: dict) -> None:
    name = str((data or {}).get("name") or "")
    if name:
        _check(name)


def _on_plugin_failed(data: dict) -> None:
    name = str((data or {}).get("name") or "")
    if name:
        CTX.log("warn", f"supply-chain: plugin '{name}' failed to load — "
                        f"its files stay fingerprinted")


# ------------------------------------------------------------------ hooks
def on_load(ctx) -> None:
    global CTX
    CTX = ctx
    ctx.on_event("plugin.loaded", _on_plugin_loaded)
    ctx.on_event("plugin.failed", _on_plugin_failed)
    # first sweep: pin everything already on disk
    pins = _load_pins()
    current = _scan_now()
    fresh = 0
    for name, fp in current.items():
        if name not in pins:
            pins[name] = fp
            fresh += 1
    _save_pins(pins)
    ctx.log("info", f"plugin-supply-chain-guard loaded — mode={_mode()}, "
                    f"{len(pins)} plugin(s) pinned ({fresh} new)")


def on_unload(ctx) -> None:
    ctx.log("info", "plugin-supply-chain-guard unloaded")


# --------------------------------------------------------------- actions
def action_supply_report(params: dict, run_ctx: dict) -> tuple[bool, str]:
    pins = _load_pins()
    current = _scan_now()
    drifted = [n for n in current if n in pins and
               (pins[n].get("manifest") != current[n]["manifest"]
                or pins[n].get("entry") != current[n]["entry"])]
    unpinned = [n for n in current if n not in pins]
    risky = {n: _review(n, current[n].get("permissions") or {})
             for n in current}
    risky = {n: f for n, f in risky.items() if f}
    facts = run_ctx.setdefault("facts", {})
    facts["supply_report"] = {"pinned": len(pins), "drifted": drifted,
                              "unpinned": unpinned, "risky": list(risky)}
    lines = [f"pinned {len(pins)}, drifted {len(drifted)}, "
             f"unpinned {len(unpinned)}, risky {len(risky)}"]
    for n in drifted[:8]:
        lines.append(f"  DRIFT {n} "
                     f"({pins[n].get('version')} -> "
                     f"{current[n].get('version')})")
    for n in unpinned[:8]:
        lines.append(f"  NEW {n}")
    for n, f in list(risky.items())[:8]:
        lines.append(f"  RISKY {n}: {f[0][:80]}")
    return True, "; ".join(lines)[:280]


def action_supply_repin(params: dict, run_ctx: dict) -> tuple[bool, str]:
    current = _scan_now()
    _save_pins(current)
    facts = run_ctx.setdefault("facts", {})
    facts["supply_repin"] = {"pinned": len(current),
                             "ts": time.time()}
    if CTX is not None:
        CTX.log("warn", f"supply-chain: {len(current)} plugin(s) re-pinned "
                        f"by admin decision (drift accepted)")
    return True, f"re-pinned {len(current)} plugin(s) at the current state"
