"""TarelGo AIA — TarelGo Hub client: join a federation hosted on another
aia-service copy anywhere on the internet.

v1.2.0. The client side of the Hub protocol: fetch the hub's well-known
document, run hello -> proof (sign the nonce with THIS node's key) -> accept,
store the issued certificate, then keep membership alive with signed
heartbeat envelopes (the scheduler job runs every 60 s while joined).

Every owner of an aia-service copy may join any federation this way; the
right to CREATE a federation stays with the hub's owner only (TGF §2/§3).

Kernel 1.3.3 — graceful degradation (the "no silent hangs" wave):

- discovery()/heartbeat() failures NEVER leave the node blind: the last
  good discovery/certificate material is served from the local cache with
  an honest `stale` mark and the "last verified HH:MM" stamp (TTL
  TARELGO_FED_CACHE_TTL, default 10 min);
- every transition is a kernel event: federation.stale (fresh -> stale),
  federation.unavailable (no cache at all), federation.revoked (the hub
  rejected this member) — security-audit and null1-core journal them;
- health_state() is the single fresh / stale / unavailable source the
  panel indicator and the tarelgo-hub hub_health action render.
"""
import base64
import json
import secrets
import time
from datetime import datetime, timezone

import httpx

from . import config, db, federation, identity as ident
from .plugins import events as bus

CLIENT_VERSION = "1.2.1"
JOIN_TIMEOUT = 15.0
HEARTBEAT_INTERVAL_SEC = 60
_CACHE_KEY = "hub_discovery_cache"
_CACHE_TS_KEY = "hub_discovery_ts"
_HEALTH_KEY = "hub_health"


class HubError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message


def _post(url: str, payload: dict, timeout: float = JOIN_TIMEOUT) -> dict:
    try:
        r = httpx.post(url, json=payload, timeout=timeout,
                       headers={"User-Agent": f"tarelgo-aia/{CLIENT_VERSION}"})
    except httpx.HTTPError as exc:
        raise HubError(0, "network", f"hub unreachable: {exc}") from exc
    try:
        body = r.json()
    except ValueError as exc:
        raise HubError(r.status_code, "bad_response",
                       f"hub returned non-JSON (HTTP {r.status_code})") from exc
    if r.status_code >= 400 or body.get("ok") is False:
        raise HubError(r.status_code, body.get("error", "http_error"),
                       body.get("message", f"HTTP {r.status_code}"))
    return body


def _get(url: str, timeout: float = JOIN_TIMEOUT) -> httpx.Response:
    try:
        return httpx.get(url, timeout=timeout,
                         headers={"User-Agent": f"tarelgo-aia/{CLIENT_VERSION}"})
    except httpx.HTTPError as exc:
        raise HubError(0, "network", f"hub unreachable: {exc}") from exc


def probe(hub_url: str) -> dict:
    """GET /.well-known/tarelgo-hub.json — the pre-join health check."""
    base = hub_url.rstrip("/")
    r = _get(base + "/.well-known/tarelgo-hub.json")
    if r.status_code != 200:
        raise HubError(r.status_code, "not_a_hub",
                       f"no TarelGo Hub well-known doc at {base} (HTTP {r.status_code})")
    doc = r.json()
    if not doc.get("tarelgo-hub"):
        raise HubError(400, "not_a_hub", f"{base} is not a TarelGo Hub")
    return doc


def make_envelope(action: str, params: dict | None = None,
                  to_tga: str = "*", federation_id: str = "") -> dict:
    """Signed envelope per TGF §6: canonical JSON + Ed25519 of the node key."""
    me = federation._local_identity()
    env = {
        "version": 1,
        "trace_id": "00-" + secrets.token_hex(8) + "-" + secrets.token_hex(8) + "-00",
        "from_tga": me.tga,
        "to_tga": to_tga,
        "action": action,
        "params": params or {},
        "ts": time.time(),
        "nonce": secrets.token_urlsafe(16),
        "federation_id": federation_id,
        "via": "direct",
    }
    env["signature"] = me.sign_obj(env)
    return env


def join(hub_url: str, display_name: str = "", public_url: str = "",
         role: str = "member") -> dict:
    """Full join flow against a remote Hub. Idempotent-safe: joining twice
    with the same identity returns 'already_member' from the hub and the
    local mirror stays consistent."""
    if federation.mode() == "off":
        raise HubError(403, "mode_off", "TARELGO_FEDERATION_MODE=off — enable "
                       "preview/core first")
    federation.check_transport()
    base = hub_url.rstrip("/")
    if federation.local_federation():
        raise HubError(409, "already_core", "this node hosts its own federation — "
                       "leave it before joining another")
    wk = probe(base)
    hello = _post(base + "/hub/v1/join/hello", {
        "tga": federation._local_identity().tga,
        "instance_id_hash": federation._local_identity().iid_hash,
        "pubkey": federation._local_identity().public_key_pem,
        "version": CLIENT_VERSION,
    })
    me = federation._local_identity()
    nonce = hello["nonce"].encode("utf-8")
    _post(base + "/hub/v1/join/proof", {
        "challenge_id": hello["challenge_id"],
        "signature": base64.b64encode(me.node.sign(nonce)).decode("ascii"),
    })
    accept = _post(base + "/hub/v1/join/accept", {
        "challenge_id": hello["challenge_id"],
        "terms_hash": hello["terms_hash"],
        "display_name": (display_name or f"TarelGo AIA {me.tga[-8:]}")[:80],
        "public_url": (public_url or config.PUBLIC_URL)[:200],
        "role": role,
    })
    fed = accept["federation"]
    cert = accept["certificate"]
    # Trust check: the certificate MUST verify against the core pubkey the
    # hub itself published in the well-known doc.
    core_pub = wk.get("core_pubkey") or fed.get("core_pubkey", "")
    if core_pub and not federation.verify_certificate(cert, core_pub):
        raise HubError(401, "cert_forged", "certificate does not verify against "
                       "the hub's published core key — refusing to store it")
    rec = federation.register_remote_federation(
        fed["tgf"], fed["federation_name"], fed["federation_core_tga"], base,
        display_name=display_name, public_url=public_url)
    federation.store_certificate(cert)  # the local certificates[] copy
    db.kv_set("hub_last_heartbeat", "0")
    db.event("info", "federation",
             f"Joined federation '{fed['federation_name']}' ({fed['tgf']}) via {base}")
    return {"federation": rec, "certificate": cert,
            "members_count": accept.get("members_count")}


def heartbeat(hub_url: str | None = None) -> dict | None:
    """One signed heartbeat. Returns the hub answer or None when not joined
    (the scheduler job swallows None quietly). A failure flips the health
    state to stale and emits federation.stale — never a silent hang."""
    fed = federation.joined_federation()
    if not fed:
        return None
    base = (hub_url or fed["hub_url"]).rstrip("/")
    env = make_envelope("heartbeat", federation_id=fed["tgf"], to_tga=fed["federation_core_tga"])
    try:
        body = _post(base + "/hub/v1/heartbeat", env)
    except HubError as exc:
        _health_mark_failure(exc)
        if exc.code in ("revoked", "member_revoked", "certificate_revoked") or exc.status == 403:
            _emit_fed_event("federation.revoked",
                            {"tgf": fed["tgf"], "hub": base,
                             "reason": exc.message[:160]})
            db.event("warn", "federation",
                     f"membership rejected by the hub ({exc.code}) — "
                     f"revocation window: see README-FEDERATION.md")
        raise
    db.kv_set("hub_last_heartbeat", str(int(time.time())))
    _health_mark_ok()
    if body.get("status") == "revoked" or body.get("member_status") == "revoked":
        _emit_fed_event("federation.revoked",
                        {"tgf": fed["tgf"], "hub": base,
                         "reason": "heartbeat answer carries revoked status"})
    return body


def leave(hub_url: str | None = None) -> dict:
    """Signed leave + local kill-switch. Local-only state also flips if the
    hub is unreachable (the node never stays trapped in a federation)."""
    fed = federation.joined_federation() or federation.local_federation()
    out = {"hub_confirmed": False}
    if fed and fed["is_local"] == 0:
        base = (hub_url or fed["hub_url"]).rstrip("/")
        try:
            env = make_envelope("leave", federation_id=fed["tgf"],
                                to_tga=fed["federation_core_tga"])
            _post(base + "/hub/v1/leave", env)
            out["hub_confirmed"] = True
        except HubError as exc:
            db.event("warn", "federation",
                     f"hub leave failed ({exc.code}) — leaving locally anyway")
    out.update(federation.leave_federation())
    return out


def discovery(hub_url: str | None = None, force: bool = False) -> dict:
    """Fetch discovery.json, respecting the 30 s min polling interval
    (TGF §6). Falls back to the last cached copy on ANY failure — with an
    honest `_stale` / `_last_verified` mark (never silently fresh); a node
    with no cache at all raises after emitting federation.unavailable."""
    fed = federation.joined_federation() or federation.local_federation()
    base = (hub_url or (fed["hub_url"] if fed else federation.hub_url())).rstrip("/")
    if not base:
        raise HubError(400, "no_hub", "no hub URL configured")
    last = float(db.kv_get(_CACHE_TS_KEY, "0") or 0)
    cached = db.kv_get(_CACHE_KEY, "")
    if not force and time.time() - last < 30 and cached:
        return json.loads(cached)
    try:
        r = _get(base + "/hub/v1/discovery.json")
        if r.status_code != 200:
            raise HubError(r.status_code, "discovery_failed", f"HTTP {r.status_code}")
        doc = r.json()
        db.kv_set(_CACHE_KEY, json.dumps(doc, ensure_ascii=False))
        db.kv_set(_CACHE_TS_KEY, str(int(time.time())))
        _health_mark_ok()
        return doc
    except HubError:
        if not cached:
            _health_mark_failure(HubError(0, "network", "no cached discovery"))
            _emit_fed_event("federation.unavailable",
                            {"hub": base, "reason": "no cached discovery material"})
            raise
        doc = json.loads(cached)
        doc["_stale"] = True
        doc["_last_verified"] = _verified_stamp(last)
        doc["_source"] = "cache"
        _health_mark_failure(HubError(0, "network", "serving stale cache"))
        return doc
    except ValueError as exc:   # non-JSON body — cache still wins
        if not cached:
            _emit_fed_event("federation.unavailable",
                            {"hub": base, "reason": f"bad discovery body: {exc}"})
            raise HubError(0, "bad_response", f"discovery body is not JSON: {exc}")
        doc = json.loads(cached)
        doc["_stale"] = True
        doc["_last_verified"] = _verified_stamp(last)
        doc["_source"] = "cache"
        return doc


# ------------------------------------------------------- health (kernel 1.3.3)
def _verified_stamp(ts: float) -> str:
    if not ts:
        return ""
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))


def _emit_fed_event(event: str, data: dict) -> None:
    """Kernel-side health transition -> one journal line + one bus event
    (security-audit / null1-core journal the federation.* family)."""
    try:
        db.event("warn", "federation",
                 f"{event}: {json.dumps(data, ensure_ascii=False)[:300]}")
    except Exception:  # noqa: BLE001
        pass
    try:
        bus.emit(event, dict(data or {}))
    except Exception:  # noqa: BLE001
        pass


def _health_read() -> dict:
    raw = db.kv_get(_HEALTH_KEY, "")
    try:
        state = json.loads(raw) if raw else {}
        return state if isinstance(state, dict) else {}
    except ValueError:
        return {}


def _health_write(state: dict) -> None:
    db.kv_set(_HEALTH_KEY, json.dumps(state, ensure_ascii=False))


def _health_mark_ok() -> None:
    prev = _health_read()
    if prev.get("state") not in ("fresh", None):
        db.event("info", "federation", "hub is answering again — state fresh")
    _health_write({"state": "fresh", "last_ok": time.time(),
                   "last_error": "", "checked_at": time.time()})


def _health_mark_failure(exc: HubError | None = None) -> None:
    """One failed touch of the hub: fresh decays to stale (the cache ages),
    a node that never verified stays unavailable. Events fire on TRANSITION
    only — a dead hub must not spam the bus."""
    prev = _health_read()
    last_ok = float(prev.get("last_ok") or 0)
    now = time.time()
    new_state = "stale" if last_ok else "unavailable"
    if new_state != prev.get("state"):
        reason = exc.message[:160] if exc else "hub unreachable"
        if new_state == "stale":
            _emit_fed_event("federation.stale",
                            {"last_verified": _verified_stamp(last_ok),
                             "reason": reason})
        else:
            _emit_fed_event("federation.unavailable",
                            {"reason": reason,
                             "last_error": exc.code if exc else "error"})
    _health_write({"state": new_state, "last_ok": last_ok,
                   "last_error": (exc.code if exc else "error"),
                   "checked_at": now})


def health_state() -> dict:
    """The single source for the panel indicator and the hub_health action:
    fresh / stale / unavailable (local_only when this node has no hub at
    all), with the honest "last verified HH:MM" stamp."""
    fed = federation.joined_federation()
    if not fed and not federation.local_federation():
        return {"state": "local_only", "last_verified": "", "age_sec": None,
                "ttl_sec": config.TARELGO_FED_CACHE_TTL}
    state = _health_read()
    ttl = float(config.TARELGO_FED_CACHE_TTL)
    last_ok = float(state.get("last_ok") or 0)
    cache_ts = float(db.kv_get(_CACHE_TS_KEY, "0") or 0)
    verified = last_ok or cache_ts
    age = (time.time() - verified) if verified else None
    if not verified:
        current = "unavailable"
    elif age <= ttl and state.get("state") == "fresh":
        # fresh = the last TOUCH of the hub succeeded AND the data is within
        # TTL. A young cache with a dead hub is still stale — the TZ contract:
        # "the hub is unreachable -> work on the cache with a stale mark".
        current = "fresh"
    else:
        current = "stale"
    return {"state": current,
            "last_verified": _verified_stamp(verified),
            "last_verified_hhmm": (time.strftime("%H:%M", time.localtime(verified))
                                   if verified else ""),
            "age_sec": int(age) if age is not None else None,
            "ttl_sec": ttl,
            "last_error": state.get("last_error", ""),
            "hub": fed.get("hub_url", "") if fed else federation.hub_url()}


# ------------------------------------------------------------ scheduler glue
def heartbeat_job() -> None:
    """APScheduler job (started by the web routes module): one heartbeat,
    full crash isolation — the hub being down must never hurt the node."""
    try:
        if federation.joined_federation():
            heartbeat()
    except HubError as exc:
        db.event("warn", "federation", f"heartbeat failed: {exc.code} — will retry")
    except Exception as exc:  # noqa: BLE001 — scheduler job must never crash
        db.event("error", "federation", f"heartbeat job error: {exc}")


def start_heartbeat_scheduler(scheduler_obj) -> None:
    """Add the heartbeat job to the existing APScheduler instance."""
    try:
        scheduler_obj.add_job(
            heartbeat_job, "interval", seconds=HEARTBEAT_INTERVAL_SEC,
            id="tg_hub_heartbeat", replace_existing=True, max_instances=1,
            coalesce=True)
    except Exception as exc:  # noqa: BLE001
        db.event("error", "federation", f"heartbeat scheduler failed to start: {exc}")
