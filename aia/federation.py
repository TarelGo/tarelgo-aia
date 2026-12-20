"""TarelGo AIA — TarelGo Federation core: data + certificates + ledger.

v1.2.0 (TGF v2.5, R1 scope pulled together with the Hub network). This
module owns the federation DATA model:

- tg_federations        — one row per federation this node knows about
                          (its own draft/core federation or a remote one it
                          joined through a Hub).
- tg_federation_members — the single members registry: kind node|external,
                          id tga_|tgw_, role core|member|provider|consumer,
                          status candidate|active|probation|degraded|revoked|left.
- tg_certificates       — signed membership certificates (multi-federation
                          ready: exactly one is_default among active).
- tg_ledger             — append-only federation journal with a SHA-256 hash
                          chain (prev_hash/record_hash) per the TGF spec.
- tg_nonce_cache        — replay protection store (used by aia.hub).

Roles: the Architector (= the Creator of this AIA, the program owner) is the
only one who may CREATE a federation; its tga_ becomes federation_core_tga
forever. Any other aia-service owner on the internet may JOIN through the
Hub (aia.hub / aia.hub_client). federation_name may be renamed exactly ONCE.

Federation mode semantics (TARELGO_FEDERATION_MODE):
- off     — identity exists, federation subsystem idle, UI says Local only.
- preview — local drafts allowed, no network doors.
- core    — full federation + Hub network (default in 1.2.0 when the Hub is
            enabled; network doors open, mesh transport stays refused).
"""
import base64
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from . import config, db, identity as ident

# ------------------------------------------------------------------ config
def _env(key, default=""):
    return config.env(key, default)


def mode() -> str:
    m = _env("TARELGO_FEDERATION_MODE", "preview").strip().lower()
    return m if m in ("off", "preview", "core") else "preview"


def network_enabled() -> bool:
    """Hub doors are open only in core mode with the hub flag on."""
    return mode() == "core" and _env("TARELGO_HUB_ENABLED", "1") == "1"


def hub_url() -> str:
    return _env("TARELGO_HUB_URL").rstrip("/")


def is_hub_server() -> bool:
    return _env("TARELGO_HUB_ROLE", "auto").strip().lower() in ("server", "host") or (
        _env("TARELGO_HUB_ROLE", "auto").strip().lower() == "auto" and not hub_url()
    )


def transport() -> str:
    t = _env("TARELGO_HUB_TRANSPORT", "direct").strip().lower()
    return t if t in ("direct", "relay", "mesh") else "direct"


_RELAY_WARNED = False


def check_transport(t: str | None = None) -> str:
    """The EFFECTIVE transport. Kernel 1.3.3: `relay` was a data-only stub
    since 1.1.0 and the network never grew a relay topology — a dead flag
    must not sit silently in the config. It now falls back to `direct`
    with ONE honest warning (deduped per process); mesh keeps its loud
    1.x refusal (the panel maps it to HTTP 501, never a silent 200)."""
    global _RELAY_WARNED
    t = (t or transport()).strip().lower()
    if t == "mesh":
        # TGF: mesh transport is a 2.0.0+ item; every 1.x build refuses it.
        raise NotImplementedError("hub transport 'mesh' is not implemented "
                                  "(available in a later release)")
    if t == "relay":
        if not _RELAY_WARNED:
            _RELAY_WARNED = True
            db.event("warn", "federation",
                     "TARELGO_HUB_TRANSPORT=relay is not implemented — "
                     "falling back to direct (was a silent stub since 1.1.0)")
        return "direct"
    return t


# ------------------------------------------------------------------ schema
SCHEMA = """
CREATE TABLE IF NOT EXISTS tg_federations(
  tgf TEXT PRIMARY KEY,
  federation_name TEXT NOT NULL,
  federation_core_tga TEXT NOT NULL,
  is_local INTEGER DEFAULT 1,          -- 1: this node hosts/created it; 0: joined via a remote Hub
  hub_url TEXT DEFAULT '',
  federation_url TEXT DEFAULT '',
  renamed_at TEXT,
  rename_locked INTEGER DEFAULT 0,
  charter_version INTEGER DEFAULT 1,
  charter_hash TEXT DEFAULT '',
  status TEXT DEFAULT 'active',        -- active | left
  created_at TEXT DEFAULT (datetime('now')),
  updated_at TEXT
);
CREATE TABLE IF NOT EXISTS tg_federation_members(
  tgf TEXT NOT NULL,
  member_id TEXT NOT NULL,             -- tga_ (node) | tgw_ (external, reserved)
  member_kind TEXT DEFAULT 'node',     -- node | external
  role TEXT DEFAULT 'member',          -- core | member | provider | consumer
  status TEXT DEFAULT 'candidate',     -- candidate | active | probation | degraded | revoked | left
  display_name TEXT DEFAULT '',
  public_url TEXT DEFAULT '',
  instance_id_hash TEXT DEFAULT '',
  public_key TEXT DEFAULT '',          -- PEM
  joined_at TEXT DEFAULT (datetime('now')),
  last_seen TEXT,
  PRIMARY KEY (tgf, member_id)
);
CREATE TABLE IF NOT EXISTS tg_certificates(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  tgf TEXT NOT NULL,
  tga TEXT NOT NULL,
  instance_id_hash TEXT NOT NULL,
  pubkey TEXT NOT NULL,                -- PEM of the member node key
  role TEXT DEFAULT 'member',
  caps TEXT DEFAULT '[]',
  quotas TEXT DEFAULT '{}',
  issued_at TEXT DEFAULT (datetime('now')),
  expires_at TEXT,
  signature TEXT NOT NULL,             -- Ed25519 of the federation core
  status TEXT DEFAULT 'active',        -- active | revoked | superseded
  priority INTEGER DEFAULT 100,
  is_default INTEGER DEFAULT 0,
  superseded_by TEXT DEFAULT '',
  certificate_hash TEXT DEFAULT '',
  UNIQUE (tgf, tga, issued_at)
);
CREATE TABLE IF NOT EXISTS tg_ledger(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT DEFAULT (datetime('now')),
  kind TEXT NOT NULL,                  -- federation.create | member.join | ...
  federation_id TEXT DEFAULT '',
  payload TEXT DEFAULT '{}',           -- canonical JSON
  prev_hash TEXT DEFAULT '',
  record_hash TEXT NOT NULL,
  trace_id TEXT DEFAULT ''             -- W3C trace id
);
CREATE INDEX IF NOT EXISTS idx_tg_ledger_kind ON tg_ledger(kind);
CREATE TABLE IF NOT EXISTS tg_nonce_cache(
  peer_id TEXT NOT NULL,
  nonce TEXT NOT NULL,
  seq INTEGER DEFAULT 0,
  expires_at INTEGER NOT NULL,
  PRIMARY KEY (peer_id, nonce)
);
CREATE INDEX IF NOT EXISTS idx_tg_nonce_exp ON tg_nonce_cache(expires_at);
CREATE TABLE IF NOT EXISTS tg_hub_challenges(
  challenge_id TEXT PRIMARY KEY,
  tga TEXT NOT NULL,
  instance_id_hash TEXT DEFAULT '',
  pubkey TEXT DEFAULT '',
  nonce TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  status TEXT DEFAULT 'open'           -- open | proven | accepted | expired
);
CREATE TABLE IF NOT EXISTS tg_participants(
  kind TEXT NOT NULL,                  -- node | external | federation
  pid TEXT NOT NULL,
  subtype TEXT DEFAULT '',
  status TEXT DEFAULT 'active',
  meta TEXT DEFAULT '{}',
  PRIMARY KEY (kind, pid)
);
"""


def ensure_schema() -> None:
    con = db.connect()
    try:
        con.executescript(SCHEMA)
        con.commit()
    finally:
        con.close()


ensure_schema()  # import-time: any entrypoint gets a ready schema (db.init style)


# ------------------------------------------------------------------ ledger
def ledger_append(kind: str, payload: dict, federation_id: str = "",
                  trace_id: str = "") -> str:
    prev = db.one("SELECT record_hash FROM tg_ledger ORDER BY id DESC LIMIT 1")
    prev_hash = prev["record_hash"] if prev else "0" * 64
    ts = _now()
    body = {"kind": kind, "federation_id": federation_id, "payload": payload, "ts": ts}
    record_hash = hashlib.sha256(
        ident.canonical_json(body) + prev_hash.encode()).hexdigest()
    db.ex("INSERT INTO tg_ledger(kind,federation_id,payload,prev_hash,record_hash,"
          "trace_id,ts) VALUES(?,?,?,?,?,?,?)",
          [kind, federation_id, json.dumps(payload, ensure_ascii=False),
           prev_hash, record_hash, trace_id, ts])
    return record_hash


def ledger_verify() -> bool:
    rows = db.q("SELECT * FROM tg_ledger ORDER BY id")
    prev = "0" * 64
    for r in rows:
        body = {"kind": r["kind"], "federation_id": r["federation_id"],
                "payload": json.loads(r["payload"] or "{}"), "ts": r["ts"]}
        h = hashlib.sha256(ident.canonical_json(body) + prev.encode()).hexdigest()
        if r["prev_hash"] != prev or r["record_hash"] != h:
            return False
        prev = r["record_hash"]
    return True


# ------------------------------------------------------------------ certs
def certificate_hash_of(cert: dict) -> str:
    body = {k: v for k, v in cert.items() if k != "certificate_hash"}
    return base64.urlsafe_b64encode(
        hashlib.sha256(ident.canonical_json(body)).digest()).decode().rstrip("=")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def issue_certificate(tgf: str, tga: str, instance_id_hash: str, pubkey_pem: str,
                      role: str = "member", caps: list | None = None,
                      quotas: dict | None = None, ttl_days: int = 365,
                      sign_key=None, is_default: int | None = None,
                      priority: int = 100) -> dict:
    """Issue + store a federation certificate signed by the federation core.

    The core of a LOCAL federation signs with its own node key (the founder
    IS the core). Remote certificates arrive already signed.
    """
    # TGF: exactly one is_default among active certificates per node.
    if is_default is None:
        is_default = 0 if db.one(
            "SELECT 1 FROM tg_certificates WHERE is_default=1 AND status='active'") else 1
    if is_default and db.one(
            "SELECT 1 FROM tg_certificates WHERE is_default=1 AND status='active'"):
        raise ValueError("another active certificate is already marked is_default "
                         "(multi-federation: exactly one default allowed)")
    cert = {
        "federation_id": tgf,
        "tga": tga,
        "instance_id_hash": instance_id_hash,
        "pubkey": pubkey_pem,
        "role": role,
        "caps": caps or ["actions", "ledger.read", "discovery.read"],
        "quotas": quotas or {"join_rate": "10/min", "verify_rate": "60/min"},
        "issued_at": _now(),
        "expires_at": (datetime.now(timezone.utc) + timedelta(days=ttl_days))
        .strftime("%Y-%m-%dT%H:%M:%SZ"),
        "priority": priority,
        "is_default": int(is_default),
    }
    sig_key = sign_key or _local_identity()
    cert["signature"] = sig_key.sign_obj(cert)
    cert["certificate_hash"] = certificate_hash_of(cert)
    db.ex("INSERT INTO tg_certificates(tgf,tga,instance_id_hash,pubkey,role,caps,quotas,"
          "issued_at,expires_at,signature,status,priority,is_default,certificate_hash) "
          "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          [tgf, tga, instance_id_hash, pubkey_pem, role,
           json.dumps(cert["caps"]), json.dumps(cert["quotas"]),
           cert["issued_at"], cert["expires_at"], cert["signature"], "active",
           priority, cert["is_default"], cert["certificate_hash"]])
    return cert


def certificate_signed_body(cert: dict) -> dict:
    """Rebuild the exact payload that was signed, from either an in-memory
    certificate dict or a tg_certificates row (keys differ: tgf vs
    federation_id, JSON-encoded caps/quotas)."""
    def _jsonish(v, default):
        if isinstance(v, str):
            try:
                return json.loads(v)
            except ValueError:
                return default
        return v if v is not None else default
    return {
        "federation_id": cert.get("federation_id", cert.get("tgf", "")),
        "tga": cert["tga"],
        "instance_id_hash": cert["instance_id_hash"],
        "pubkey": cert["pubkey"],
        "role": cert["role"],
        "caps": _jsonish(cert.get("caps"), []),
        "quotas": _jsonish(cert.get("quotas"), {}),
        "issued_at": cert["issued_at"],
        "expires_at": cert["expires_at"],
        "priority": cert.get("priority", 100),
        "is_default": int(cert.get("is_default", 0)),
    }


def verify_certificate(cert: dict, core_pubkey_pem: str) -> bool:
    sig = cert.get("signature", "")
    if not sig or not core_pubkey_pem:
        return False
    return ident.verify_pem(core_pubkey_pem,
                            ident.canonical_json(certificate_signed_body(cert)), sig)


_identity_obj = None


def _local_identity():
    global _identity_obj
    if _identity_obj is None:
        _identity_obj = ident.Identity()
    return _identity_obj


def relocalize(data_dir=None):
    """Tests / multi-instance: point the cached identity at another data dir."""
    global _identity_obj
    _identity_obj = ident.Identity(data_dir)
    return _identity_obj


# ------------------------------------------------------------------ lifecycle
def create_federation(name: str | None = None) -> dict:
    """Create the local federation. Owner-only (enforced by the panel route:
    an authenticated admin session IS the program owner). The creator's tga_
    becomes federation_core_tga — immutable while the federation exists."""
    ident_rec = _local_identity().rec
    if db.one("SELECT 1 FROM tg_federations WHERE is_local=1 AND status='active'"):
        raise ValueError("this node already hosts a federation")
    if mode() == "off":
        raise ValueError("TARELGO_FEDERATION_MODE=off — enable preview/core first")
    tgf = ident.new_tgf()
    tga = ident_rec["tga"]
    name = (name or "").strip()[:80] or f"TarelGo Federation {tgf[-8:]}"
    db.ex("INSERT INTO tg_federations(tgf,federation_name,federation_core_tga,is_local,"
          "hub_url,federation_url,charter_version,charter_hash,status) "
          "VALUES(?,?,?,?,?,?,?,?,?)",
          [tgf, name, tga, 1, "", "", 1,
           hashlib.sha256(f"charter:{tgf}".encode()).hexdigest(), "active"])
    db.ex("INSERT INTO tg_federation_members(tgf,member_id,member_kind,role,status,"
          "display_name,public_url,instance_id_hash,public_key,joined_at) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)",
          [tgf, tga, "node", "core", "active",
           f"Core {tga[-8:]}", "", _local_identity().iid_hash,
           _local_identity().public_key_pem, _now()])
    cert = issue_certificate(tgf, tga, _local_identity().iid_hash,
                             _local_identity().public_key_pem, role="core",
                             sign_key=_local_identity(), is_default=1)
    db.ex("UPDATE tg_federations SET updated_at=? WHERE tgf=?", [_now(), tgf])
    if ident_rec.get("tgf") != tgf:
        ident_rec["tgf"] = tgf
        ident._save(ident_rec, ident._data_path(ident.IDENTITY_FILE))
    ledger_append("federation.create", {"tgf": tgf, "name": name, "core": tga,
                                        "certificate_hash": cert["certificate_hash"]}, tgf)
    db.event("info", "federation",
             f"Federation '{name}' created ({tgf}) — core {tga}")
    return federation(tgf)


def federation(tgf: str) -> dict | None:
    row = db.one("SELECT * FROM tg_federations WHERE tgf=?", [tgf])
    return dict(row) if row else None


def local_federation() -> dict | None:
    row = db.one("SELECT * FROM tg_federations WHERE is_local=1 AND status='active' "
                 "ORDER BY created_at DESC LIMIT 1")
    return dict(row) if row else None


def joined_federation() -> dict | None:
    """The remote federation this node joined through a Hub, if any."""
    row = db.one("SELECT * FROM tg_federations WHERE is_local=0 AND status='active' "
                 "ORDER BY created_at DESC LIMIT 1")
    return dict(row) if row else None


def rename_federation(new_name: str, actor_tga: str = "") -> dict:
    """One-time rename (TGF §2/§9): only before rename_locked; the panel route
    additionally requires the owner session AND the core/founder role."""
    fed = local_federation()
    if not fed:
        raise ValueError("no local federation")
    if fed["rename_locked"]:
        raise ValueError("federation_name was already renamed once — locked forever")
    new_name = (new_name or "").strip()[:80]
    if not new_name:
        raise ValueError("new name required")
    db.ex("UPDATE tg_federations SET federation_name=?, renamed_at=?, rename_locked=1, "
          "updated_at=? WHERE tgf=?", [new_name, _now(), _now(), fed["tgf"]])
    ledger_append("federation.rename", {"tgf": fed["tgf"], "from": fed["federation_name"],
                                        "to": new_name}, fed["tgf"])
    db.event("warn", "federation",
             f"Federation renamed to '{new_name}' — rename is now locked")
    return federation(fed["tgf"])


def register_remote_federation(tgf: str, name: str, core_tga: str, hub_url: str,
                               display_name: str = "", public_url: str = "") -> dict:
    """Mirror row for a federation hosted on another node's Hub."""
    if db.one("SELECT 1 FROM tg_federations WHERE tgf=?", [tgf]):
        raise ValueError("federation already known locally")
    me = _local_identity()
    db.ex("INSERT INTO tg_federations(tgf,federation_name,federation_core_tga,is_local,"
          "hub_url,status) VALUES(?,?,?,?,?,?)", [tgf, name, core_tga, 0, hub_url, "active"])
    db.ex("INSERT INTO tg_federation_members(tgf,member_id,member_kind,role,status,"
          "display_name,public_url,instance_id_hash,public_key,joined_at) "
          "VALUES(?,?,?,?,?,?,?,?,?,?)",
          [tgf, me.tga, "node", "member", "active", display_name or f"Node {me.tga[-8:]}",
           public_url, me.iid_hash, me.public_key_pem, _now()])
    ident_rec = me.rec
    if not ident_rec.get("tgf"):
        ident_rec["tgf"] = tgf
        ident._save(ident_rec, ident._data_path(ident.IDENTITY_FILE))
    ledger_append("member.join.remote", {"tgf": tgf, "hub": hub_url, "tga": me.tga}, tgf)
    return federation(tgf)


def leave_federation() -> dict:
    """Kill-switch (TGF §3/§9): every role may leave. Local state flips to
    'left'; the signed hub leave (if joined remotely) is sent by hub_client."""
    me = _local_identity()
    out = {"left": []}
    for fed in db.q("SELECT * FROM tg_federations WHERE status='active'"):
        db.ex("UPDATE tg_federation_members SET status='left' WHERE tgf=? AND member_id=?",
              [fed["tgf"], me.tga])
        db.ex("UPDATE tg_federations SET status='left', updated_at=? WHERE tgf=?",
              [_now(), fed["tgf"]])
        db.ex("UPDATE tg_certificates SET status='revoked' WHERE tgf=? AND tga=?",
              [fed["tgf"], me.tga])
        ledger_append("member.leave", {"tgf": fed["tgf"], "tga": me.tga}, fed["tgf"])
        out["left"].append(fed["tgf"])
    if out["left"]:
        ident_rec = me.rec
        ident_rec["tgf"] = None
        ident._save(ident_rec, ident._data_path(ident.IDENTITY_FILE))
        db.event("warn", "federation",
                 f"Left federation(s): {', '.join(out['left'])} — node is Local only now")
    return out


def members(tgf: str | None = None, statuses: tuple = ("active",)) -> list[dict]:
    tgf = tgf or (local_federation() or joined_federation() or {}).get("tgf")
    if not tgf:
        return []
    marks = ",".join("?" for _ in statuses)
    rows = db.q(f"SELECT * FROM tg_federation_members WHERE tgf=? AND status IN ({marks}) "
                "ORDER BY joined_at", [tgf, *statuses])
    return [dict(r) for r in rows]


def member(tgf: str, member_id: str) -> dict | None:
    row = db.one("SELECT * FROM tg_federation_members WHERE tgf=? AND member_id=?",
                 [tgf, member_id])
    return dict(row) if row else None


def upsert_member(tgf: str, member_id: str, **fields) -> None:
    known = member(tgf, member_id)
    cols = ("member_kind", "role", "status", "display_name", "public_url",
            "instance_id_hash", "public_key", "last_seen")
    if known:
        sets, args = [], []
        for c in cols:
            if c in fields:
                sets.append(f"{c}=?")
                args.append(fields[c])
        if sets:
            args += [tgf, member_id]
            db.ex(f"UPDATE tg_federation_members SET {', '.join(sets)} "
                  "WHERE tgf=? AND member_id=?", args)
    else:
        db.ex("INSERT INTO tg_federation_members(tgf,member_id,member_kind,role,status,"
              "display_name,public_url,instance_id_hash,public_key,joined_at) "
              "VALUES(?,?,?,?,?,?,?,?,?,?)",
              [tgf, member_id, fields.get("member_kind", "node"),
               fields.get("role", "member"), fields.get("status", "candidate"),
               fields.get("display_name", ""), fields.get("public_url", ""),
               fields.get("instance_id_hash", ""), fields.get("public_key", ""), _now()])


def mark_member_left(tgf: str, member_id: str) -> None:
    db.ex("UPDATE tg_federation_members SET status='left' WHERE tgf=? AND member_id=?",
          [tgf, member_id])
    db.ex("UPDATE tg_certificates SET status='revoked' WHERE tgf=? AND tga=?",
          [tgf, member_id])
    ledger_append("member.leave", {"tgf": tgf, "tga": member_id}, tgf)


# ------------------------------------------------------------------ state
def membership_state() -> dict:
    """The single source for the dashboard Federation Membership block
    (TGF §11.1): Local only / Draft federation / joined state with core,
    role, members count, rename availability."""
    me = _local_identity()
    fed = local_federation() or joined_federation()
    if not fed:
        return {"state": "local_only", "mode": mode(), "tga": me.tga,
                "tgf": None, "instance_id": me.instance_id,
                "fingerprint": me.fingerprint, "hub_url": hub_url(),
                "hub_role": "server" if is_hub_server() else "client"}
    mine = member(fed["tgf"], me.tga) or {}
    role = mine.get("role") or ("core" if fed["federation_core_tga"] == me.tga else "member")
    return {
        "state": "joined",
        "mode": mode(),
        "tga": me.tga,
        "tgf": fed["tgf"],
        "federation_name": fed["federation_name"],
        "federation_core_tga": fed["federation_core_tga"],
        "is_core": fed["federation_core_tga"] == me.tga,
        "is_local": bool(fed["is_local"]),
        "role": role,
        "status": mine.get("status", "active"),
        "joined_at": mine.get("joined_at", ""),
        "rename_locked": bool(fed["rename_locked"]),
        "members_count": len(members(fed["tgf"])),
        "members": members(fed["tgf"]),
        "hub_url": fed["hub_url"] or hub_url(),
        "hub_role": "server" if is_hub_server() else "client",
        "certificate": default_certificate(fed["tgf"], me.tga),
        "instance_id": me.instance_id,
        "fingerprint": me.fingerprint,
    }


def store_certificate(cert: dict) -> None:
    """Persist a certificate RECEIVED from a hub (already signed remotely;
    stored verbatim with its hash). Part of the local certificates[] set."""
    db.ex("INSERT OR IGNORE INTO tg_certificates(tgf,tga,instance_id_hash,pubkey,role,"
          "caps,quotas,issued_at,expires_at,signature,status,priority,is_default,"
          "certificate_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
          [cert["federation_id"], cert["tga"], cert["instance_id_hash"],
           cert["pubkey"], cert["role"], json.dumps(cert.get("caps", [])),
           json.dumps(cert.get("quotas", {})), cert["issued_at"],
           cert["expires_at"], cert["signature"], "active",
           cert.get("priority", 100), cert.get("is_default", 0),
           cert.get("certificate_hash") or certificate_hash_of(cert)])


def default_certificate(tgf: str, tga: str) -> dict | None:
    row = db.one("SELECT * FROM tg_certificates WHERE tgf=? AND tga=? AND status='active' "
                 "ORDER BY is_default DESC, priority ASC LIMIT 1", [tgf, tga])
    return dict(row) if row else None

# ------------------------------------------------- 1.1.0 compatibility layer
# The kernel (startup + the dashboard Federation block) calls the 1.1.0
# draft-era entry points. Every contract stays; the behavior underneath is
# the 1.2.0 core: create makes a REAL federation, certificates are signed,
# the ledger is a hash chain, joining/leaving are live network operations.
class FederationError(ValueError):
    pass


class FederationLocked(FederationError):
    pass


class PermissionDenied(PermissionError):
    pass


def ensure() -> None:
    """Boot hook (app startup): the schema is ensured at import time; kept
    so the startup stays symmetric with identity.ensure()."""
    return None


def create_draft(name: str = "", actor_tga: str = "") -> dict:
    """1.1.0 name kept. Since 1.2.0 creating IS the real thing: the founder
    becomes federation_core_tga forever. Works in preview (data only) and
    core (network on); refused in off mode and on a second create."""
    try:
        return create_federation(name or None)
    except ValueError as exc:
        msg = str(exc)
        if "already hosts" in msg:
            raise FederationLocked(msg) from exc
        raise FederationError(msg) from exc


def get_active() -> dict | None:
    fed = local_federation() or joined_federation()
    return dict(fed) if fed else None


def role_label_of(role: str, is_core: bool) -> str:
    if is_core:
        return "Core / founder"
    return {"member": "Member", "provider": "Provider",
            "consumer": "Consumer"}.get(str(role), str(role or "Member"))


def get_active_dict() -> dict | None:
    """The dashboard block payload (1.1.0 shape, 1.2.0 data)."""
    me = _local_identity()
    fed = local_federation() or joined_federation()
    if not fed:
        return None
    mine = member(fed["tgf"], me.tga) or {}
    is_core = fed["federation_core_tga"] == me.tga
    return {
        "tgf": fed["tgf"],
        "federation_name": fed["federation_name"],
        "federation_core_tga": fed["federation_core_tga"],
        "is_core": is_core,
        "role_label": role_label_of(mine.get("role", "member"), is_core),
        "members_count": len(members(fed["tgf"])),
        "rename_allowed": is_core and not bool(fed["rename_locked"]),
        "federation_rename_locked": bool(fed["rename_locked"]),
        "federation_renamed_at": fed["renamed_at"] or "",
        "created_at": fed["created_at"],
        "certificate": default_certificate(fed["tgf"], me.tga) or {},
    }


def view() -> dict:
    """The dashboard Federation Membership payload (§11.1). Never raises."""
    try:
        me = _local_identity()
        fed = get_active_dict()
        m = mode()
    except Exception as exc:  # noqa: BLE001 — the block must always render
        return {"available": False, "joined": False,
                "mode": mode(), "error": str(exc)[:160]}
    out = {
        "available": True,
        "mode": m,
        "mode_core_error": False,  # core is supported since 1.2.0
        "joined": bool(fed),
        "tga": me.tga,
        "tgf": me.rec.get("tgf") or "",
        "can_create_draft": m != "off" and not fed,
        "hub_role": "server" if is_hub_server() else "client",
        "network_on": network_enabled(),
        "ledger_ok": ledger_verify(),
    }
    if fed:
        cert = fed.get("certificate") or {}
        cert_check = {"ok": False, "detail": "no certificate"}
        try:
            cert_check = verify_certificate_integrity(cert)
        except Exception:  # noqa: BLE001 — the block must always render
            pass
        mine = member(fed["tgf"], me.tga) or {}
        out.update({
            "federation_name": fed["federation_name"],
            "tgf_active": fed["tgf"],
            "role": "core" if fed["is_core"] else str(mine.get("role", "member")),
            "role_label": fed["role_label"],
            "status": "active",
            "core_tga": fed["federation_core_tga"],
            "joined_at": fed.get("created_at", ""),
            "members_count": fed["members_count"],
            "is_core": fed["is_core"],
            "rename_allowed": fed["rename_allowed"],
            "rename_locked": fed["federation_rename_locked"],
            "renamed_at": fed["federation_renamed_at"],
            "cert_id": cert.get("id"),
            "cert_role": cert.get("role"),
            "cert_hash": (cert.get("certificate_hash") or "")[:16],
            "cert_ok": bool(cert_check.get("ok")),
            "cert_detail": str(cert_check.get("detail", ""))[:160],
        })
    return out


def certificates(federation_id: str | None = None, active_only: bool = True) -> list:
    """The certificate set of a federation (1.1.0 contract)."""
    tgf = federation_id or (local_federation() or joined_federation() or {}).get("tgf")
    if not tgf:
        return []
    sql = "SELECT * FROM tg_certificates WHERE tgf=?"
    if active_only:
        sql += " AND status='active'"
    return [dict(r) for r in db.q(sql + " ORDER BY id", [tgf])]


def verify_certificate_integrity(cert_row: dict) -> dict:
    """1.1.0 contract ({'ok': bool, 'detail': str}). 1.2.0: recompute the
    certificate hash, and verify the signature when the signer key is the
    local node key (the founder's own certificate)."""
    if not cert_row:
        return {"ok": False, "detail": "no certificate"}
    row = dict(cert_row)
    body = certificate_signed_body(row)
    full = dict(body)
    full["signature"] = row.get("signature", "")
    ok = (certificate_hash_of(full) == row.get("certificate_hash"))
    detail = "hash ok" if ok else "certificate_hash mismatch"
    me = _local_identity()
    if ok and local_federation() and row.get("tga") == me.tga:
        sig_ok = verify_certificate(full, me.public_key_pem)
        ok = ok and sig_ok
        detail += "; node-key signature ok" if sig_ok else "; signature INVALID"
    if ok and not local_federation():
        detail += "; verified at join time by the hub client"
    return {"ok": bool(ok), "detail": detail[:160]}


def leave(actor_tga: str = "", reason: str = "") -> bool:
    """Kill-switch (1.1.0 contract, bool answer)."""
    out = leave_federation()
    return bool(out.get("left"))
