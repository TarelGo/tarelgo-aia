"""TarelGo AIA — TarelGo Hub client: join a federation hosted on another
aia-service copy anywhere on the internet.

v1.2.0. The client side of the Hub protocol: fetch the hub's well-known
document, run hello -> proof (sign the nonce with THIS node's key) -> accept,
store the issued certificate, then keep membership alive with signed
heartbeat envelopes (the scheduler job runs every 60 s while joined).

Every owner of an aia-service copy may join any federation this way; the
right to CREATE a federation stays with the hub's owner only (TGF §2/§3).
"""
import base64
import json
import secrets
import time
from datetime import datetime, timezone

import httpx

from . import config, db, federation, identity as ident

CLIENT_VERSION = "1.2.0"
JOIN_TIMEOUT = 15.0
HEARTBEAT_INTERVAL_SEC = 60


class HubError(RuntimeError):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message


# ------------------------------------------------------------ hub health
# v1.3.3 graceful degradation contract: the hub being DOWN must never
# break the node — discovery serves the cached copy with an honest stale
# mark, and the health indicator walks unavailable -> fresh -> stale.
_health_state = "unavailable"


def _emit(event: str, data: dict) -> None:
    """One event-bus emission; never raises (observations must not hurt)."""
    try:
        from .plugins import events as _events
        _events.emit(event, data)
    except Exception:  # noqa: BLE001 — a missing bus must not hurt the client
        pass


def _health_mark_ok() -> None:
    """A successful hub touch: the state is fresh again."""
    global _health_state
    if _health_state != "fresh":
        db.event("info", "federation", f"hub health: {_health_state} -> fresh")
    _health_state = "fresh"


def _health_fail() -> None:
    """A failed hub touch: fresh -> stale (announced once); a node that
    never reached the hub stays 'unavailable'."""
    global _health_state
    if _health_state == "fresh":
        _health_state = "stale"
        db.event("warn", "federation",
                 "hub health: fresh -> stale — serving cached federation state")
        _emit("federation.stale", {"state": "stale"})


def health_state() -> dict:
    """The hub health indicator: {'state': 'fresh' | 'stale' |
    'unavailable'} plus the last successful touch timestamp."""
    return {"state": _health_state,
            "last_ok": int(float(db.kv_get("hub_last_heartbeat", "0") or 0))}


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
    (the scheduler job swallows None quietly)."""
    fed = federation.joined_federation()
    if not fed:
        return None
    base = (hub_url or fed["hub_url"]).rstrip("/")
    env = make_envelope("heartbeat", federation_id=fed["tgf"], to_tga=fed["federation_core_tga"])
    try:
        body = _post(base + "/hub/v1/heartbeat", env)
    except HubError as exc:
        _health_fail()
        if exc.status == 403 or "revok" in f"{exc.code} {exc.message}".lower():
            # the hub evicted this node — announce it loudly (README-FEDERATION.md)
            _emit("federation.revoked", {"tgf": fed["tgf"], "code": exc.code})
        raise
    db.kv_set("hub_last_heartbeat", str(int(time.time())))
    _health_mark_ok()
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
    (TGF §6). Falls back to the last cached copy on any failure."""
    fed = federation.joined_federation() or federation.local_federation()
    base = (hub_url or (fed["hub_url"] if fed else federation.hub_url())).rstrip("/")
    if not base:
        raise HubError(400, "no_hub", "no hub URL configured")
    last = float(db.kv_get("hub_discovery_ts", "0") or 0)
    if not force and time.time() - last < 30:
        cached = db.kv_get("hub_discovery_cache", "")
        if cached:
            return json.loads(cached)
    try:
        r = _get(base + "/hub/v1/discovery.json")
        if r.status_code != 200:
            raise HubError(r.status_code, "discovery_failed", f"HTTP {r.status_code}")
        doc = r.json()
    except HubError as exc:
        return _stale_or_raise(base, exc)
    doc.pop("_stale", None)
    doc.pop("_last_verified", None)
    db.kv_set("hub_discovery_cache", json.dumps(doc, ensure_ascii=False))
    db.kv_set("hub_discovery_ts", str(int(time.time())))
    _health_mark_ok()
    return doc


def _stale_or_raise(base: str, exc: HubError) -> dict:
    """The discovery promise: any hub failure falls back to the last
    cached copy with an honest _stale/_last_verified mark; with no cache
    at all the error is loud and federation.unavailable fires (no hang,
    no silent freshness)."""
    cached = db.kv_get("hub_discovery_cache", "")
    if not cached:
        _health_fail()
        _emit("federation.unavailable", {"hub": base, "error": exc.message})
        raise exc
    doc = json.loads(cached)
    doc["_stale"] = True
    doc["_last_verified"] = int(float(db.kv_get("hub_discovery_ts", "0") or 0))
    _health_fail()
    db.event("warn", "federation",
             f"discovery failed ({exc.code}) — serving the cached copy as _stale")
    return doc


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
