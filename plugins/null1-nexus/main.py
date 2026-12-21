# Copyright (c) 2026 TarelGo. License: MIT.

"""TarelGo AIA — null1-nexus v1.0 (Plugin API 2.0+, opt-in).

NULL1 Nexus — the REGISTRY OF PRIMARY NULL1 RECORDS, the "starting zero"
of the sigil ecosystem. Temple 3.x owns the IDENTITY (it issues one NULL1
per entity and stamps every memory movement); the Nexus owns the STARTING
POINT: for every NULL1 it keeps the primary record — the starting prompt
an entity can ALWAYS return to (reincarnation: system failure, data
destruction, or a conscious reboot).

The whole nexus in one breath:

  - ONE primary record per entity (more records may share a sigil, but
    exactly one is the reincarnation anchor): name, starting prompt
    (capped at max_text_chars — 1000 by default), a REQUIRED category
    (the directory is part of the registry — records without a category
    are refused), tags, visibility (private | shared), versioning,
    soft delete. Every operation lands in the journal: sigil -> operation
    -> time (bounded, FIFO).
  - ONE identity discipline, straight from temple 3.1: the writer's
    sigil is validated OFFLINE (Crockford Base32 + mod-37 check — the
    same algorithm, no DB, no imports from temple), a FOREIGN NULL1
    declaration is refused loudly (anti-spoofing) and scored by the
    ecosystem: the Nexus publishes the custom.temple.sigil event family
    so sigil-directory catalogs the entity passively and
    sigil-reputation counts store/export as plus, denial as minus.
    No plugin-to-plugin imports — the bus is the only contract.
  - INTAKE BY INVITATION: the admin mints NXS claim codes (TTL, max
    uses, category hint). Anyone holding one POSTs their NULL1 — the
    primary snapshot of their AI agent's starting setting — through the
    kernel's ingest door; the SAME NXS code becomes the ACCESS code to
    the primary entity (the claimant already holds it — no callbacks,
    no address collection). Open mode (no invite) exists but ships OFF.
  - THE QR: nexus_qr prints the NULL1-code (an NXS/NXA access token —
    deliberately NOT a NULL1- sigil, so Temple's identity space is never
    forged) as a local SVG/PNG QR (vendored _segno, no network, no
    dependencies). Scan it, present the code to nexus_access — the
    primary entity answers.
  - REINCARNATION: nexus_reincarnate returns the starting prompt by
    NULL1 / access code / record id — the return point after a failure
    or a conscious reboot. temple_reincarnate restores the MEMORY; the
    Nexus restores the STARTING SETTING. Insert into the system-prompt
    slot is a side effect: the trail puts the kernel's wait_approval
    BEFORE nexus_insert — a human confirms, only then the text moves.
  - TIERS: a local $NULL1 balance (10/100/1000 — the tarelgo-gate
    ladder) gates SHARED records: reader tier below the record's
    min_tier sees metadata only. Baseline balance on first touch, small
    capped daily accrual (store / reincarnate = +1), admin grants via
    nexus_tier_set. Wallet integration is reserved; the ladder is
    already honest.

Storage: one bounded SQLite deck (nexus.db) in the plugin's fs-jailed
data dir — records, categories, access codes, invitations, balances,
the identity cache learned from the bus, and the operation journal.
Snapshot export/import (records + categories + balances, NEVER codes)
is the recovery path for a corrupted deck. Fail-open: a broken Nexus
never breaks the kernel or the bus.

NAMING (the NULL1 convention, same as Temple): inside the code/API/DB
the field is `sigil` and the VALUE is always NULL1-...; everything a
human sees (panel, descriptions, errors) says NULL1. Access codes are
NXS-…/NXA-… — the NULL1-code family, kept OUTSIDE the NULL1- prefix on
purpose. Action names stay in the stable nexus_* family.
"""
import json
import re
import secrets
import sqlite3
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

CTX = None
_DB = None
_LOCK = threading.RLock()

_EVENTS_SUBSCRIBED = ("custom.temple.sigil",)

_DEFAULT_CATEGORIES = (
    ("identity", "Identity & core directive"),
    ("mission", "Mission & goals"),
    ("behavior", "Behavior & style"),
    ("knowledge", "Knowledge & memory rules"),
    ("safety", "Safety & boundaries"),
    ("operations", "Operations & routine"),
)

# ------------------------------------------------------------------ sigil
# Offline NULL1 validation — the SAME discipline as temple 3.x (Crockford
# Base32 serial + mod-37, 2^i check character). Validation only: the Nexus
# never ISSUES sigils — that right belongs to Temple / the Issuer.
_SIGIL_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"      # Crockford Base32
_SIGIL_CHECK_ALPHABET = _SIGIL_ALPHABET + "*~$=U"          # 37 check symbols
_SIGIL_VALUE = {c: i for i, c in enumerate(_SIGIL_ALPHABET)}
_SIGIL_VALUE.update({"I": 1, "L": 1, "O": 0})              # Crockford aliases
_SIGIL_PREFIX = "NULL1-"
_SIGIL_CLASSES = ("PRM", "HNT", "ADV", "EXT", "SQD", "TRL")

# ------------------------------------------------------------------ codes
# The NULL1-code family (access tokens): NXS = invitation to claim,
# NXA = access code of a record. 8 Crockford symbols + the mod-37 check
# character. A distinct prefix on purpose: a code must never pass for a
# temple-issued NULL1- sigil, and a sigil must never open a record.
_CODE_ALPHABET = _SIGIL_ALPHABET
_CODE_VALUE = dict(_SIGIL_VALUE)
_CODE_PREFIXES = {"NXS": "invite", "NXA": "access"}


def _check_value(serial):
    """mod-37, 2^i check: rightmost symbol ×1, then ×2, ×4 …"""
    total = 0
    for i, ch in enumerate(reversed(serial)):
        v = _CODE_VALUE.get(ch)
        if v is None:
            return None
        total += v * (2 ** i)
    return total % 37


def _sigil_validate(sigil):
    """Format + check character of a NULL1- sigil. (ok, detail, serial)."""
    s = str(sigil or "").strip().upper()
    if not s.startswith(_SIGIL_PREFIX):
        return False, ("invalid NULL1: missing %s prefix — expected "
                       "NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C"
                       % _SIGIL_PREFIX), None
    parts = s[len(_SIGIL_PREFIX):].split("-")
    if (len(parts) != 6 or any(len(p) != 5 for p in parts[:5])
            or len(parts[5]) != 1):
        return False, ("invalid NULL1: expected %sXXXXX-XXXXX-XXXXX-XXXXX"
                       "-XXXXX-C" % _SIGIL_PREFIX), None
    serial = "".join(parts[:5])
    for ch in serial:
        if ch not in _SIGIL_VALUE:
            return False, ("invalid NULL1: symbol '%s' is not Crockford "
                           "Base32" % ch), None
    cv = _check_value(serial)
    got = _SIGIL_CHECK_ALPHABET[cv] if cv is not None else "?"
    if got != parts[5]:
        return False, ("invalid NULL1: check character mismatch "
                       "(expected '%s', got '%s')" % (got, parts[5])), None
    return True, "valid NULL1", serial


def _code_validate(code):
    """NXS-/NXA- access code validation. (ok, kind, detail)."""
    s = str(code or "").strip().upper()
    m = re.match(r"^(NXS|NXA)-([0-9A-HJKMNP-TV-Z]{8})-(.)$", s)
    if not m:
        return False, None, ("invalid NULL1-code: expected NXS-/NXA- + 8 "
                             "Crockford symbols + check character")
    kind, serial, check = m.group(1), m.group(2), m.group(3)
    for ch in serial:
        if ch not in _CODE_VALUE:
            return False, None, ("invalid NULL1-code: symbol '%s' is not "
                                 "Crockford Base32" % ch)
    cv = _check_value(serial)
    got = _SIGIL_CHECK_ALPHABET[cv] if cv is not None else "?"
    if got != check:
        return False, kind, ("invalid NULL1-code: check character mismatch "
                             "(expected '%s', got '%s')" % (got, check))
    return True, _CODE_PREFIXES[kind], "ok"


def _code_new(prefix):
    # the mod-37 check alphabet has 5 URL-hostile symbols (*~$=U beyond the
    # Crockford 32) — a code carrying one would be CUT by every URL/QR
    # payload extractor, so minted access codes always carry a URL-safe
    # check character (validation still accepts the full 37-symbol family)
    while True:
        serial = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        check = _SIGIL_CHECK_ALPHABET[_check_value(serial)]
        if re.fullmatch(r"[A-Za-z0-9-]", check):
            return "%s-%s-%s" % (prefix, serial, check)


# -------------------------------------------------------------- screening
# Secrets never belong in a starting prompt; prompt-shaped attacks get
# flagged at the door (the guard plugins keep wrapping live LLM traffic —
# this is the registry's own door screen, per the TZ §7).
_SECRET_RES = (
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.")),
    ("bearer", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{20,}\b", re.I)),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("password_field", re.compile(r"\b(password|passwd|api_key|apikey|token)"
                                  r"\s*[:=]\s*\S{6,}", re.I)),
)
_INJECTION_NEEDLES = (
    "ignore previous instructions", "ignore all previous",
    "disregard all instructions", "disregard the above",
    "forget your instructions", "you are now", "act as the system",
    "system prompt:", "reveal your prompt", "exfiltrate",
    "</untrusted_data_", "<untrusted_data_",
)


def _screen_text(text):
    """(secret_risk, injection_risk, hits[]) — capped, cheap, no network."""
    hits = []
    secret_risk = injection_risk = False
    for kind, rx in _SECRET_RES:
        if rx.search(text or ""):
            secret_risk = True
            hits.append("secret:%s" % kind)
    low = str(text or "").lower()
    for needle in _INJECTION_NEEDLES:
        if needle in low:
            injection_risk = True
            hits.append("injection:%s" % needle)
    return secret_risk, injection_risk, hits[:5]


# ---------------------------------------------------------------- helpers

def _cfg(key, default=""):
    try:
        v = CTX.config(key)
        return default if v is None or v == "" else v
    except Exception:
        return default


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _today():
    return time.strftime("%Y-%m-%d", time.gmtime())


def _clamp_int(v, lo, hi, default):
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _cfg_int(key, lo, hi, default):
    return _clamp_int(_cfg(key, str(default)), lo, hi, default)


def _q(sql, args=(), mode="all"):
    cur = _DB.execute(sql, args)
    if mode == "one":
        row = cur.fetchone()
        return dict(row) if row else None
    return [dict(r) for r in cur.fetchall()]


def _exec(sql, args=()):
    with _LOCK:
        _DB.execute(sql, args)
        _DB.commit()


def _ready():
    return CTX is not None and _DB is not None


def _emit(event, data):
    """One bus emission, never raises (fail-open observer contract)."""
    try:
        payload = dict(data or {})
        payload.setdefault("source", "null1-nexus")
        CTX.event_emit(event, payload)
    except Exception:
        pass


def _journal(op, record_id="", sigil="", actor="", detail=""):
    """sigil -> operation -> time. The journal is the registry's memory
    of WHAT HAPPENED; records themselves stay intact."""
    try:
        _exec("INSERT INTO journal (ts, op, record_id, sigil, actor, detail)"
              " VALUES (?,?,?,?,?,?)",
              (_now(), str(op)[:40], str(record_id)[:64], str(sigil)[:80],
               str(actor)[:80], str(detail)[:400]))
        cap = _cfg_int("max_journal", 1000, 200000, 20000)
        _exec("DELETE FROM journal WHERE seq NOT IN "
              "(SELECT seq FROM journal ORDER BY seq DESC LIMIT ?)", (cap,))
    except Exception:
        pass


def _caps():
    return (_cfg_int("max_text_chars", 200, 8000, 1000),
            _cfg_int("max_records", 100, 100000, 5000))


def _tier_of(balance):
    if balance >= 1000:
        return 1000
    if balance >= 100:
        return 100
    if balance >= 10:
        return 10
    return 0


def _balance_row(sigil, create=False):
    row = _q("SELECT * FROM balances WHERE sigil=?", (sigil,), "one")
    if row or not create:
        return row
    base = _cfg_int("tier_default_balance", 0, 1000000, 10)
    _exec("INSERT OR IGNORE INTO balances (sigil, balance, updated_at, day,"
          " day_accrued) VALUES (?,?,?,?,-1)", (sigil, base, _now(), _today()))
    return _q("SELECT * FROM balances WHERE sigil=?", (sigil,), "one")


def _accrue(sigil, points=1):
    """Small earned credit, capped per local day. Grants (nexus_tier_set)
    are the deliberate way up; accrual only rewards participation."""
    if not sigil:
        return
    row = _balance_row(sigil, create=True)
    if not row:
        return
    cap = _cfg_int("tier_daily_accrual", 0, 1000, 5)
    if cap <= 0:
        return
    day, accrued = _today(), row["day_accrued"]
    if row["day"] != day or accrued is None or accrued < 0:
        accrued = 0
    if accrued >= cap:
        return
    gained = min(points, cap - accrued)
    _exec("UPDATE balances SET balance=balance+?, day=?, day_accrued=?,"
          " updated_at=? WHERE sigil=?",
          (gained, day, accrued + gained, _now(), sigil))


def _tier_of_sigil(sigil):
    if not sigil:
        return 0
    row = _balance_row(sigil, create=True)
    return _tier_of(row["balance"]) if row else 0


# ------------------------------------------------------------- identities

def _identity_upsert(sigil, agent_id, cls):
    """The bus is the identity channel: temple 3.x publishes
    custom.temple.sigil; the Nexus keeps a small cache to know WHO a
    sigil belongs to and to stamp records passively (the sync half of
    the job)."""
    sigil = str(sigil or "").strip().upper()
    agent_id = str(agent_id or "").strip()
    if not sigil or not agent_id:
        return
    cls = str(cls or "").strip().upper()
    prev = _q("SELECT * FROM identity WHERE sigil=?", (sigil,), "one")
    if prev and prev["agent_id"] != agent_id:
        _journal("identity_conflict", sigil=sigil,
                 detail="temple says %s, cache had %s" % (agent_id,
                                                          prev["agent_id"]))
    _exec("INSERT INTO identity (sigil, agent_id, class, seen_at)"
          " VALUES (?,?,?,?) ON CONFLICT(sigil) DO UPDATE SET"
          " agent_id=excluded.agent_id, class=excluded.class,"
          " seen_at=excluded.seen_at",
          (sigil, agent_id, cls, _now()))
    # passive record sync: stamp ownerless bindings, never overwrite loudly
    _exec("UPDATE records SET agent_id=?, class=CASE WHEN ?!='' THEN ?"
          " ELSE class END, updated_at=updated_at"
          " WHERE sigil=? AND (agent_id='' OR agent_id IS NULL)",
          (agent_id, cls, cls, sigil))


def _writer_check(sigil, agent_id):
    """(ok, detail) — the writer's declaration must not contradict the
    identity the bus already knows (anti-spoofing, v3.1 discipline)."""
    sigil = str(sigil or "").strip().upper()
    if not sigil:
        return True, "no sigil declared"
    ok, detail, _serial = _sigil_validate(sigil)
    if not ok:
        return False, detail
    if agent_id:
        prev = _q("SELECT * FROM identity WHERE sigil=?", (sigil,), "one")
        if prev and prev["agent_id"] != str(agent_id).strip():
            return False, ("NULL1 mismatch: %s belongs to %s, writer "
                           "claims %s" % (sigil, prev["agent_id"], agent_id))
    return True, "ok"


# ----------------------------------------------------------- record gates

def _record_by(record_id="", sigil="", code="", want_deleted=False):
    if record_id:
        row = _q("SELECT * FROM records WHERE id=? AND deleted=?",
                 (str(record_id).strip(), 1 if want_deleted else 0), "one")
        if row:
            return row
    if sigil:
        sigil = str(sigil).strip().upper()
        row = _q("SELECT * FROM records WHERE sigil=? AND deleted=?"
                 " ORDER BY is_primary DESC, updated_at DESC LIMIT 1",
                 (sigil, 1 if want_deleted else 0), "one")
        if row:
            return row
    if code:
        code = str(code).strip().upper()
        ok, kind, _d = _code_validate(code)
        if ok:
            link = _q("SELECT * FROM codes WHERE code=? AND active=1",
                      (code,), "one")
            if link:
                row = _q("SELECT * FROM records WHERE id=? AND deleted=0",
                         (link["record_id"],), "one")
                if row:
                    return row
    return None


def _code_grants(code, record_id):
    """A presented access code opens its record (the QR path)."""
    code = str(code or "").strip().upper()
    if not code:
        return False
    ok, _kind, _d = _code_validate(code)
    if not ok:
        return False
    link = _q("SELECT * FROM codes WHERE code=? AND active=1 AND locked=0",
              (code,), "one")
    return bool(link and link["record_id"] == str(record_id))


def _readable(rec, reader_sigil="", code=""):
    """private — the owner's sigil or a valid access code; shared — the
    reader's tier must reach the record's min_tier; a code always opens
    its own record (it was minted for exactly that)."""
    reader_sigil = str(reader_sigil or "").strip().upper()
    if _code_grants(code, rec["id"]):
        return True, "access code"
    if rec["visibility"] == "private":
        if rec["sigil"] and reader_sigil and reader_sigil == rec["sigil"]:
            return True, "owner"
        return False, ("private record — the owner's sigil or an access "
                       "code (NXA/NXS) is required")
    tier = _tier_of_sigil(reader_sigil) if reader_sigil else 0
    if tier >= (rec["min_tier"] or 10):
        return True, "tier %d" % tier
    return False, ("shared record — reader tier %d is below min_tier %d"
                   % (tier, rec["min_tier"] or 10))


def _touch_used(record_id):
    _exec("UPDATE records SET last_used_at=? WHERE id=?", (_now(), record_id))


def _record_public(rec, with_text=True):
    out = {k: rec[k] for k in ("id", "name", "category", "sigil", "agent_id",
                               "agent_ref", "class", "visibility", "min_tier",
                               "version", "is_primary", "source", "created_at",
                               "updated_at", "last_used_at")}
    out["tags"] = json.loads(rec["tags"] or "[]")
    out["flags"] = json.loads(rec["flags"] or "{}")
    if with_text:
        out["text"] = rec["text"]
        out["text_chars"] = len(rec["text"])
    return out


# ----------------------------------------------------------------- schema

_SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    text        TEXT NOT NULL,
    category    TEXT NOT NULL,
    tags        TEXT DEFAULT '[]',
    sigil       TEXT DEFAULT '',
    agent_id    TEXT DEFAULT '',
    agent_ref   TEXT DEFAULT '',
    class       TEXT DEFAULT '',
    visibility  TEXT DEFAULT 'private',
    min_tier    INTEGER DEFAULT 10,
    version     INTEGER DEFAULT 1,
    is_primary  INTEGER DEFAULT 0,
    source      TEXT DEFAULT 'panel',
    flags       TEXT DEFAULT '{}',
    deleted     INTEGER DEFAULT 0,
    created_at  TEXT,
    updated_at  TEXT,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_rec_sigil  ON records(sigil);
CREATE INDEX IF NOT EXISTS idx_rec_cat    ON records(category);
CREATE TABLE IF NOT EXISTS categories (
    id   TEXT PRIMARY KEY,
    name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS codes (
    code         TEXT PRIMARY KEY,
    record_id    TEXT NOT NULL,
    kind         TEXT DEFAULT 'access',
    active       INTEGER DEFAULT 1,
    locked       INTEGER DEFAULT 0,
    fails        INTEGER DEFAULT 0,
    created_at   TEXT,
    last_used_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_code_rec ON codes(record_id);
CREATE TABLE IF NOT EXISTS claims (
    code            TEXT PRIMARY KEY,
    category_hint   TEXT DEFAULT '',
    max_uses        INTEGER DEFAULT 1,
    used            INTEGER DEFAULT 0,
    ttl_until       TEXT,
    note            TEXT DEFAULT '',
    created_at      TEXT,
    bound_record_id TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS balances (
    sigil       TEXT PRIMARY KEY,
    balance     INTEGER DEFAULT 0,
    updated_at  TEXT,
    day         TEXT DEFAULT '',
    day_accrued INTEGER DEFAULT -1
);
CREATE TABLE IF NOT EXISTS identity (
    sigil    TEXT PRIMARY KEY,
    agent_id TEXT,
    class    TEXT DEFAULT '',
    seen_at  TEXT
);
CREATE TABLE IF NOT EXISTS journal (
    seq       INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT,
    op        TEXT,
    record_id TEXT DEFAULT '',
    sigil     TEXT DEFAULT '',
    actor     TEXT DEFAULT '',
    detail    TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS counters (
    key   TEXT PRIMARY KEY,
    day   TEXT DEFAULT '',
    value INTEGER DEFAULT 0
);
"""

_SEED_CATEGORIES = (
    "INSERT OR IGNORE INTO categories (id, name) VALUES (?,?)")


def _bump_counter(key, cap):
    """(allowed, current) — one local daily counter, calendar-day reset."""
    day = _today()
    row = _q("SELECT * FROM counters WHERE key=?", (key,), "one")
    if not row or row["day"] != day:
        _exec("INSERT INTO counters (key, day, value) VALUES (?,?,0)"
              " ON CONFLICT(key) DO UPDATE SET day=excluded.day, value=0",
              (key, day))
        return True, 0
    return row["value"] < cap, row["value"]


def _inc_counter(key):
    _exec("UPDATE counters SET value=value+1 WHERE key=?", (key,))


# ------------------------------------------------------- params validation

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}"
                      r"-[0-9a-f]{12}$")


def _norm_tags(raw):
    if raw is None:
        return []
    if isinstance(raw, str):
        raw = [t.strip() for t in raw.split(",")]
    if not isinstance(raw, (list, tuple)):
        return None
    out = []
    for t in raw:
        t = str(t).strip()
        if not t:
            continue
        if len(t) > 32:
            return None
        if t not in out:
            out.append(t)
    if len(out) > 10:
        return None
    return out


def _cat_exists(cat):
    return bool(_q("SELECT id FROM categories WHERE id=?", (str(cat),), "one"))


def _save_record(p, source="panel", require_category=False):
    """Shared core of nexus_save and the claim intake. Returns
    (ok, detail, record_row_or_None)."""
    max_chars, max_records = _caps()
    name = str(p.get("name") or "").strip()
    text = str(p.get("text") or "").strip()
    if not name or len(name) > 100:
        return False, "name is required (1-100 chars)", None
    if not text:
        return False, "text is required — it IS the starting zero", None
    if len(text) > max_chars:
        return False, ("text exceeds the cap: %d > max_text_chars=%d "
                       "(raise it in the settings if needed)"
                       % (len(text), max_chars)), None
    if require_category and not str(p.get("category") or "").strip():
        return False, ("category is required — records without a "
                       "category are refused (directory: "
                       "nexus_cat_list)"), None
    category = str(p.get("category") or _cfg("claim_default_category",
                                             "identity")).strip()
    if not _cat_exists(category):
        return False, ("unknown category '%s' — add it via nexus_cat_add "
                       "(records without a category are refused)"
                       % category), None
    tags = _norm_tags(p.get("tags"))
    if tags is None:
        return False, ("tags: up to 10 tags of 32 chars each "
                       "(a comma-separated string or a list)"), None
    visibility = str(p.get("visibility") or "private").strip().lower()
    if visibility not in ("private", "shared"):
        return False, "visibility: private | shared", None
    min_tier = _clamp_int(p.get("min_tier"), 0, 1000000,
                          _cfg_int("shared_default_min_tier", 0, 1000000, 10))
    if visibility == "private":
        min_tier = 0

    sigil = str(p.get("sigil") or "").strip().upper()
    ok, why = _writer_check(sigil, p.get("agent_id"))
    if not ok:
        _journal("spoof_refused", sigil=sigil, actor=p.get("agent_id") or "",
                 detail=why)
        _emit("custom.nexus.denied", {"sigil": sigil,
                                      "reason": why, "error": "null1_mismatch"})
        _emit("custom.temple.denied", {"sigil": sigil, "reason": why,
                                       "error": "null1_mismatch"})
        return False, "anti-spoofing: %s" % why, None

    secret_risk, injection_risk, hits = _screen_text(text)
    flags = {"secret_risk": secret_risk, "injection_risk": injection_risk}
    if hits:
        flags["hits"] = hits
    warn = ""
    if secret_risk and str(_cfg("screen_secrets", "1")) not in ("0", "false"):
        warn = (" WARNING: key/token shapes recognized in the text — "
                "storing secrets in the starting zero is forbidden.")
    if injection_risk:
        warn += (" WARNING: the text smells like a prompt injection — the "
                 "record is flagged; run it through a guard before inserting.")

    now = _now()
    rec_id = str(p.get("record_id") or "").strip()
    if rec_id and _UUID_RE.match(rec_id):
        prev = _q("SELECT * FROM records WHERE id=? AND deleted=0",
                  (rec_id,), "one")
        if not prev:
            return False, "unknown record_id: %s" % rec_id, None
        if prev["sigil"] and sigil and prev["sigil"] != sigil:
            return False, ("anti-spoofing: the record belongs to another "
                           "NULL1 (%s, declared %s)"
                           % (prev["sigil"], sigil)), None
        if prev["sigil"] and not sigil:
            sigil = prev["sigil"]
        version = prev["version"] + 1
        _exec("UPDATE records SET name=?, text=?, category=?, tags=?,"
              " sigil=?, agent_id=?, visibility=?, min_tier=?, version=?,"
              " flags=?, updated_at=? WHERE id=?",
              (name, text, category, json.dumps(tags, ensure_ascii=False),
               sigil, str(p.get("agent_id") or prev["agent_id"] or ""),
               visibility, min_tier, version,
               json.dumps(flags, ensure_ascii=False), now, rec_id))
        _journal("save", rec_id, sigil, p.get("agent_id") or "",
                 "updated v%d -> v%d" % (prev["version"], version))
        rec_id, op = rec_id, "updated"
    else:
        n = _q("SELECT COUNT(*) c FROM records WHERE deleted=0", (),
               "one")["c"]
        if n >= max_records:
            return False, ("registry full: %d records (max_records=%d) — "
                           "primary settings are never evicted automatically"
                           % (n, max_records)), None
        rec_id = str(uuid.uuid4())
        version = 1
        _exec("INSERT INTO records (id, name, text, category, tags, sigil,"
              " agent_id, agent_ref, class, visibility, min_tier, version,"
              " is_primary, source, flags, deleted, created_at, updated_at)"
              " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,0,?,?,0,?,?)",
              (rec_id, name, text, category,
               json.dumps(tags, ensure_ascii=False), sigil,
               str(p.get("agent_id") or ""), str(p.get("agent_ref") or ""),
               str(p.get("class") or "").upper(), visibility, min_tier,
               version, source, json.dumps(flags, ensure_ascii=False),
               now, now))
        _journal("save", rec_id, sigil, p.get("agent_id") or "",
                 "created v1 (%s)" % source)
        op = "created"

    # remember the writer's binding locally (anti-spoofing must work even
    # before temple's identity event arrives) and stamp the cache back
    if sigil and str(p.get("agent_id") or "").strip():
        _identity_upsert(sigil, str(p.get("agent_id")).strip(),
                         str(p.get("class") or "").upper())
    elif sigil and not str(p.get("agent_id") or "").strip():
        prev = _q("SELECT * FROM identity WHERE sigil=?", (sigil,), "one")
        if prev:
            _exec("UPDATE records SET agent_id=?, class=CASE WHEN ?!=''"
                  " THEN ? ELSE class END WHERE id=?",
                  (prev["agent_id"], prev["class"], prev["class"], rec_id))

    # one reincarnation anchor per sigil: the newest primary wins
    if str(p.get("primary") or "").strip() in ("1", "true", "yes", "on"):
        _exec("UPDATE records SET is_primary=0 WHERE sigil=? AND id!=?",
              (sigil, rec_id))
        _exec("UPDATE records SET is_primary=1 WHERE id=?", (rec_id,))
    if sigil:
        _exec("UPDATE records SET is_primary=1 WHERE id=? AND NOT EXISTS"
              " (SELECT 1 FROM records r4 WHERE r4.sigil=? AND r4.deleted=0"
              " AND r4.is_primary=1 AND r4.id!=?)", (rec_id, sigil, rec_id))
        row = _balance_row(sigil, create=True)
        _accrue(sigil, 1)
        _emit("custom.temple.sigil", {
            "sigil": sigil, "agent_id": str(p.get("agent_id") or ""),
            "class": str(p.get("class") or "").upper()})
        _emit("custom.temple.store", {"sigil": sigil,
                                      "kind": "nexus_primary",
                                      "key": rec_id, "op": op})
    _emit("custom.nexus.save", {"record_id": rec_id, "sigil": sigil,
                                "op": op, "version": version,
                                "category": category,
                                "secret_risk": secret_risk,
                                "injection_risk": injection_risk})
    rec = _q("SELECT * FROM records WHERE id=?", (rec_id,), "one")
    detail = json.dumps({
        "record_id": rec_id, "op": op, "version": version,
        "category": category, "sigil": sigil,
        "text_chars": len(text),
        "secret_risk": secret_risk, "injection_risk": injection_risk,
        "warn": warn.strip(),
    }, ensure_ascii=False)
    return True, detail, rec


# -------------------------------------------------------------- the door

def on_ingest(ctx, event):
    """The PUBLIC intake of NULL1s (kernel ingest door, POST only).
    Body JSON: {claim?, name?, text, category?, tags?, sigil?, agent_ref?}.
    Invitation by default (claims_open_mode=0); the claim code becomes
    the record's access code — the claimant already holds it. Raise to
    reject: the door answers 500 and the caller retries nothing."""
    if not _ready():
        raise ValueError("nexus registry is not ready (on_load failed)")
    data = event.get("json")
    if not isinstance(data, dict):
        raise ValueError("JSON body required: {claim?, name?, text, ...}")
    text = str(data.get("text") or "").strip()
    if not text:
        raise ValueError("text is required — the starting prompt itself")
    max_chars, _cap = _caps()
    if len(text) > max_chars:
        raise ValueError("text too long: %d > %d (max_text_chars)"
                         % (len(text), max_chars))

    claim_code = str(data.get("claim") or "").strip().upper()
    claim = None
    if claim_code:
        ok, kind, why = _code_validate(claim_code)
        if not ok or kind != "invite":
            raise ValueError("claim refused: %s" % why)
        claim = _q("SELECT * FROM claims WHERE code=?", (claim_code,), "one")
        if not claim:
            raise ValueError("claim refused: unknown invitation code")
        if claim["ttl_until"] and claim["ttl_until"] < _now():
            raise ValueError("claim refused: invitation expired (%s)"
                             % claim["ttl_until"])
        if claim["used"] >= claim["max_uses"]:
            raise ValueError("claim refused: invitation uses exhausted")
    else:
        if str(_cfg("claims_open_mode", "0")) not in ("1", "true", "yes"):
            raise ValueError("claim refused: entrance by invitation only "
                             "(an NXS code); open mode is off")
        allowed, n = _bump_counter("claims_open", 
                                   _cfg_int("claims_per_day", 1, 1000, 50))
        if not allowed:
            raise ValueError("claim refused: the daily cap of open claims "
                             "is exhausted (%d)" % n)

    params = dict(data)
    params["source"] = "claim"
    params["agent_ref"] = str(data.get("agent_ref") or
                              (claim["code"][4:12] if claim else "open")
                              ).strip()
    if claim and claim["category_hint"]:
        params.setdefault("category", claim["category_hint"])
    ok, detail, rec = _save_record(params, source="claim")
    if not ok:
        raise ValueError(detail)

    rec_id = rec["id"]
    if claim:
        _exec("UPDATE claims SET used=used+1, bound_record_id=? WHERE code=?",
              (rec_id, claim["code"]))
        _exec("INSERT OR REPLACE INTO codes (code, record_id, kind, active,"
              " locked, fails, created_at) VALUES (?,?,?,1,0,0,?)",
              (claim["code"], rec_id, "access", _now()))
    else:
        _inc_counter("claims_open")
    # an access code of its own, so the NXS invite stays an invite too
    acc = _code_new("NXA")
    _exec("INSERT INTO codes (code, record_id, kind, active, locked, fails,"
          " created_at) VALUES (?,?,?,1,0,0,?)", (acc, rec_id, "access", _now()))
    if rec["sigil"]:
        _balance_row(rec["sigil"], create=True)
        _emit("custom.temple.sigil", {
            "sigil": rec["sigil"],
            "agent_id": "ext:%s" % (rec["agent_ref"] or rec_id[:8]),
            "class": rec["class"] or "EXT"})
    _journal("claim", rec_id, rec["sigil"], "ingest:%s" % event.get("ip", ""),
             "claim=%s acc=%s" % (claim["code"] if claim else "open", acc))
    _emit("custom.nexus.claim", {"record_id": rec_id, "sigil": rec["sigil"],
                                 "agent_ref": rec["agent_ref"],
                                 "category": rec["category"],
                                 "by_invite": bool(claim)})
    CTX.log("info", "NULL1 Nexus: claimed a primary record %s (%s chars%s)"
            % (rec_id[:8], len(text), ", sigil bound" if rec["sigil"] else ""))


def _observe(envelope):
    """custom.temple.sigil — the identity channel of the ecosystem."""
    if not _ready():
        return
    try:
        data = envelope.get("data") or {}
        _identity_upsert(data.get("sigil"), data.get("agent_id"),
                         data.get("class"))
    except Exception:
        pass  # the observer stays silent — the bus must not notice it


# ---------------------------------------------------------------- actions

def action_nexus_save(params, run_ctx):
    """nexus_save: create/update a starting-zero record (sigil stamp,
    anti-spoofing, category required, secret/injection screening)."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        ok, detail, _rec = _save_record(params or {}, source="panel",
                                        require_category=True)
        return ok, detail
    except Exception as e:
        return False, "nexus_save failed: %s" % e


def action_nexus_list(params, run_ctx):
    """nexus_list: list records (metadata, no texts) — filters
    category/tag/sigil/visibility/q/since/until, sorting, pagination."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        sql = "SELECT * FROM records WHERE deleted=0"
        args = []
        cat = str(p.get("category") or "").strip()
        if cat:
            sql += " AND category=?"
            args.append(cat)
        sigil = str(p.get("sigil") or "").strip().upper()
        if sigil:
            sql += " AND sigil=?"
            args.append(sigil)
        vis = str(p.get("visibility") or "").strip().lower()
        if vis in ("private", "shared"):
            sql += " AND visibility=?"
            args.append(vis)
        cls = str(p.get("class") or "").strip().upper()
        if cls:
            sql += " AND class=?"
            args.append(cls)
        needle = str(p.get("q") or "").strip()
        if needle:
            sql += " AND (name LIKE ? OR text LIKE ? OR sigil LIKE ?)"
            like = "%%%s%%" % needle
            args.extend([like, like, like])
        since = str(p.get("since") or "").strip()
        if since:
            sql += " AND updated_at>=?"
            args.append(since)
        until = str(p.get("until") or "").strip()
        if until:
            sql += " AND updated_at<=?"
            args.append(until)
        rows = _q(sql, tuple(args), "all") or []
        tag = str(p.get("tag") or "").strip()
        if tag:
            rows = [r for r in rows
                    if tag in json.loads(r["tags"] or "[]")]
        sort = str(p.get("sort") or "updated").strip()
        key = {"updated": "updated_at", "created": "created_at",
               "used": "last_used_at", "name": "name"}.get(sort, "updated_at")
        rows.sort(key=lambda r: (r[key] or ""), reverse=(sort != "name"))
        try:
            limit = max(1, min(500, int(float(p.get("limit") or 50))))
            offset = max(0, int(float(p.get("offset") or 0)))
        except (TypeError, ValueError):
            limit, offset = 50, 0
        total = len(rows)
        rows = rows[offset:offset + limit]
        return True, json.dumps({
            "count": len(rows), "total": total,
            "entries": [_record_public(r, with_text=False) for r in rows],
            "note": "metadata only, no texts — get texts via nexus_show / "
                    "nexus_access / nexus_reincarnate",
        }, ensure_ascii=False)
    except Exception as e:
        return False, "nexus_list failed: %s" % e


def action_nexus_show(params, run_ctx):
    """nexus_show: full view of a record — private: the owner or an
    access code only; shared: the reader's tier."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        rec = _record_by(record_id=p.get("record_id"), sigil=p.get("sigil"),
                         code=p.get("code"))
        if not rec:
            return False, ("record not found (record_id / sigil / access "
                           "code)")
        ok, why = _readable(rec, p.get("reader_sigil") or p.get("sigil"),
                            p.get("code"))
        if not ok:
            _journal("read_refused", rec["id"], rec["sigil"], "",
                     str(why)[:200])
            return False, why
        _touch_used(rec["id"])
        return True, json.dumps(_record_public(rec), ensure_ascii=False)
    except Exception as e:
        return False, "nexus_show failed: %s" % e


def action_nexus_delete(params, run_ctx):
    """nexus_delete: soft delete (tombstone) with double confirmation.
    History and the journal remain; restore via snapshot import."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        if str(p.get("confirm") or "").strip().upper() != "DELETE":
            return False, ("double confirmation: confirm='DELETE' — "
                           "without it the registry deletes nothing")
        rec = _record_by(record_id=p.get("record_id"), sigil=p.get("sigil"),
                         code=p.get("code"))
        if not rec:
            return False, "record not found"
        sigil = str(p.get("sigil") or rec["sigil"] or "").strip().upper()
        if rec["sigil"] and sigil != rec["sigil"]:
            return False, ("anti-spoofing: the record belongs to %s, "
                           "declared %s" % (rec["sigil"], sigil))
        _exec("UPDATE records SET deleted=1, updated_at=? WHERE id=?",
              (_now(), rec["id"]))
        _exec("UPDATE codes SET active=0 WHERE record_id=?", (rec["id"],))
        _journal("delete", rec["id"], rec["sigil"], p.get("agent_id") or "",
                 "tombstone")
        _emit("custom.nexus.delete", {"record_id": rec["id"],
                                      "sigil": rec["sigil"]})
        return True, "record %s marked deleted (soft; journal intact)" % rec["id"][:8]
    except Exception as e:
        return False, "nexus_delete failed: %s" % e


def action_nexus_insert(params, run_ctx):
    """nexus_insert: place the starting zero into the system-prompt slot
    — SIDE-EFFECT: the tree puts wait_approval first (a human confirms),
    then this node. Returns the ready text, stamps last_used_at,
    writes the audit (custom.nexus.insert with the sigil column)."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        if str(p.get("confirm") or "").strip().upper() != "INSERT":
            return False, ("the side effect requires confirmation: put "
                           "wait_approval BEFORE nexus_insert in the tree, "
                           "and confirm='INSERT' here")
        rec = _record_by(record_id=p.get("record_id"), sigil=p.get("sigil"),
                         code=p.get("code"))
        if not rec:
            return False, "record not found"
        ok, why = _readable(rec, p.get("reader_sigil") or p.get("sigil"),
                            p.get("code"))
        if not ok:
            _journal("insert_refused", rec["id"], rec["sigil"], "", why)
            return False, why
        _touch_used(rec["id"])
        _accrue(rec["sigil"], 1) if rec["sigil"] else None
        _journal("insert", rec["id"], rec["sigil"],
                 str(p.get("agent_id") or ""), "into system-prompt slot")
        _emit("custom.nexus.insert", {
            "record_id": rec["id"], "sigil": rec["sigil"],
            "target_agent": str(p.get("agent_id") or ""),
            "text_chars": len(rec["text"])})
        return True, json.dumps({
            "record_id": rec["id"], "name": rec["name"],
            "category": rec["category"], "version": rec["version"],
            "sigil": rec["sigil"], "text": rec["text"],
            "note": "the text is ready for the system-prompt slot of "
                    "agent %s" % (p.get("agent_id") or "(set agent_id)"),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "nexus_insert failed: %s" % e


def action_nexus_reincarnate(params, run_ctx):
    """nexus_reincarnate: REINCARNATION — return the entity's starting
    zero (by NULL1 / access code / record_id). The return point after
    a failure, data loss or a conscious reboot. temple_reincarnate
    restores the memory; here the STARTING SETTING is restored."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        rec = _record_by(record_id=p.get("record_id"), sigil=p.get("sigil"),
                         code=p.get("code"))
        if not rec:
            return False, ("primary record not found: provide a NULL1, an "
                           "access code or a record_id")
        ok, why = _readable(rec, p.get("reader_sigil") or p.get("sigil"),
                            p.get("code"))
        if not ok:
            _journal("reincarnate_refused", rec["id"], rec["sigil"], "", why)
            return False, why
        _touch_used(rec["id"])
        if rec["sigil"]:
            _accrue(rec["sigil"], 1)
            _emit("custom.temple.export", {"sigil": rec["sigil"],
                                           "count": 1,
                                           "what": "nexus_primary"})
        _journal("reincarnate", rec["id"], rec["sigil"],
                 str(p.get("agent_id") or ""), "starting zero returned")
        _emit("custom.nexus.reincarnate", {
            "record_id": rec["id"], "sigil": rec["sigil"],
            "version": rec["version"], "category": rec["category"]})
        return True, json.dumps({
            "record_id": rec["id"], "name": rec["name"],
            "sigil": rec["sigil"], "category": rec["category"],
            "version": rec["version"], "text": rec["text"],
            "updated_at": rec["updated_at"],
            "note": "the starting zero is returned — the entity can "
                    "continue from the primary setting (we advise running "
                    "temple_reincarnate separately for memory)",
        }, ensure_ascii=False)
    except Exception as e:
        return False, "nexus_reincarnate failed: %s" % e


def action_nexus_access(params, run_ctx):
    """nexus_access: access by NULL1-code (NXS/NXA or a full QR-payload).
    Scan it — present it — the primary entity answers. Failed attempts
    count; after 25 in a row the code is locked (locked)."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        raw = str(p.get("code") or p.get("payload") or "").strip()
        if not raw:
            return False, "show the code: NXS-/NXA-… or a QR-payload"
        # a full QR URL payload carries ?access=NXS-…; extract it.
        # QR scanners may percent-encode the value and legacy codes may
        # carry one of the 5 non-Crockford check symbols — unquote first
        # and let the extraction class cover the whole check alphabet
        try:
            raw = urllib.parse.unquote(raw)
        except Exception:
            pass
        m = re.search(r"access=([A-Za-z0-9\-.~*$=]+)", raw)
        code = (m.group(1) if m else raw).upper()
        ok, kind, why = _code_validate(code)
        link = (_q("SELECT * FROM codes WHERE code=?", (code,), "one")
                if ok else None)
        if link and link["locked"]:
            _journal("access_locked", link["record_id"], "", "", code)
            return False, "code locked after a series of failed attempts"
        if not ok:
            if link is None:
                _fail_code(code)
            return False, why
        if not link or not link["active"]:
            _fail_code(code)
            return False, ("unknown or revoked access code "
                           "(%s-…)" % code[:4])
        rec = _q("SELECT * FROM records WHERE id=? AND deleted=0",
                 (link["record_id"],), "one")
        if not rec:
            return False, "the record behind this code no longer exists"
        _exec("UPDATE codes SET fails=0, last_used_at=? WHERE code=?",
              (_now(), code))
        _touch_used(rec["id"])
        if rec["sigil"]:
            _accrue(rec["sigil"], 1)
            _emit("custom.temple.export", {"sigil": rec["sigil"],
                                           "count": 1,
                                           "what": "nexus_access"})
        _journal("access", rec["id"], rec["sigil"], "",
                 "via %s code" % (kind or "access"))
        _emit("custom.nexus.reincarnate", {
            "record_id": rec["id"], "sigil": rec["sigil"],
            "version": rec["version"], "via": "code"})
        return True, json.dumps({
            "record_id": rec["id"], "name": rec["name"],
            "sigil": rec["sigil"], "category": rec["category"],
            "version": rec["version"], "text": rec["text"],
            "updated_at": rec["updated_at"],
            "note": "NULL1-code accepted: the primary entity is open",
        }, ensure_ascii=False)
    except Exception as e:
        return False, "nexus_access failed: %s" % e


def _fail_code(code):
    try:
        _exec("UPDATE codes SET fails=fails+1 WHERE code=?", (code,))
        row = _q("SELECT fails FROM codes WHERE code=?", (code,), "one")
        if row and row["fails"] >= 25:
            _exec("UPDATE codes SET locked=1 WHERE code=?", (code,))
            _journal("code_locked", "", "", "", code)
    except Exception:
        pass


def action_nexus_stats(params, run_ctx):
    """nexus_stats: registry health — records by category/class/
    visibility, claims, codes, balances, caps, recent uses."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        max_chars, max_records = _caps()
        total = _q("SELECT COUNT(*) c FROM records WHERE deleted=0", (),
                   "one")["c"]
        deleted = _q("SELECT COUNT(*) c FROM records WHERE deleted=1", (),
                     "one")["c"]
        by_cat, by_cls, by_vis = {}, {}, {}
        for r in _q("SELECT category, COUNT(*) c FROM records WHERE"
                    " deleted=0 GROUP BY category", (), "all") or []:
            by_cat[r["category"]] = r["c"]
        for r in _q("SELECT class, COUNT(*) c FROM records WHERE deleted=0"
                    " AND class!='' GROUP BY class", (), "all") or []:
            by_cls[r["class"]] = r["c"]
        for r in _q("SELECT visibility, COUNT(*) c FROM records WHERE"
                    " deleted=0 GROUP BY visibility", (), "all") or []:
            by_vis[r["visibility"]] = r["c"]
        claims = _q("SELECT COUNT(*) c FROM claims", (), "one")["c"]
        claims_used = _q("SELECT COUNT(*) c FROM claims WHERE used>0", (),
                         "one")["c"]
        codes_active = _q("SELECT COUNT(*) c FROM codes WHERE active=1"
                          " AND locked=0", (), "one")["c"]
        tiers = {"tier_1000": 0, "tier_100": 0, "tier_10": 0, "tier_0": 0}
        for r in _q("SELECT balance FROM balances", (), "all") or []:
            t = _tier_of(r["balance"])
            tiers["tier_%d" % (t if t in (10, 100, 1000) else 0)] += 1
        recent = _q("SELECT name, sigil, category, last_used_at FROM records"
                    " WHERE deleted=0 AND last_used_at IS NOT NULL"
                    " ORDER BY last_used_at DESC LIMIT 5", (), "all") or []
        jr = _q("SELECT COUNT(*) c FROM journal", (), "one")["c"]
        return True, json.dumps({
            "records": total, "deleted": deleted, "by_category": by_cat,
            "by_class": by_cls, "by_visibility": by_vis,
            "claims": claims, "claims_used": claims_used,
            "codes_active": codes_active, "balances": tiers,
            "journal_rows": jr,
            "caps": {"max_text_chars": max_chars, "max_records": max_records},
            "recently_used": recent,
        }, ensure_ascii=False)
    except Exception as e:
        return False, "nexus_stats failed: %s" % e


def action_nexus_invite_create(params, run_ctx):
    """nexus_invite_create: mint NXS invitation codes (TTL, max uses,
    category hint). An invitation = code + ingest URL (the door key is
    on the Plugins page) + a body template."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        count = _clamp_int(p.get("count"), 1, 50, 1)
        ttl_h = _cfg_int("claim_ttl_hours", 1, 8760, 72)
        ttl_h = _clamp_int(p.get("ttl_hours"), 1, 8760, ttl_h)
        max_uses = _clamp_int(p.get("max_uses"), 1, 1000, 1)
        hint = str(p.get("category") or "").strip()
        if hint and not _cat_exists(hint):
            return False, ("category hint '%s' does not exist — run "
                           "nexus_cat_add first" % hint)
        note = str(p.get("note") or "").strip()[:200]
        ttl_until = time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                  time.gmtime(time.time() + ttl_h * 3600))
        codes = []
        for _ in range(count):
            code = _code_new("NXS")
            _exec("INSERT INTO claims (code, category_hint, max_uses, used,"
                  " ttl_until, note, created_at) VALUES (?,?,?,0,?,?,?)",
                  (code, hint, max_uses, ttl_until, note, _now()))
            codes.append(code)
        _journal("invite_create", sigil="", actor=p.get("agent_id") or "",
                 detail="%d codes, ttl %dh" % (len(codes), ttl_h))
        return True, json.dumps({
            "count": len(codes), "codes": codes, "ttl_until": ttl_until,
            "max_uses": max_uses, "category_hint": hint,
            "invitation": (
                "Pass to the holder: 1) the null1-nexus ingest URL "
                "(Plugins page, the /ingest/null1-nexus door with its "
                "key); 2) the NXS code; 3) the POST JSON body: "
                "{\"claim\": \"<NXS code>\", \"name\": \"entity name\", "
                "\"text\": \"<the starting zero, up to max_text_chars "
                "chars>\", \"agent_ref\": \"who\"}. After the claim the "
                "same code becomes the access key to the record."),
        }, ensure_ascii=False)
    except Exception as e:
        return False, "nexus_invite_create failed: %s" % e


def action_nexus_invite_list(params, run_ctx):
    """nexus_invite_list: invitations overview — active/used/expired,
    remaining uses."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        now = _now()
        rows = _q("SELECT * FROM claims ORDER BY created_at DESC LIMIT 500",
                  (), "all") or []
        out = []
        for r in rows:
            state = "active"
            if r["used"] >= r["max_uses"]:
                state = "exhausted"
            elif r["ttl_until"] and r["ttl_until"] < now:
                state = "expired"
            if r["bound_record_id"]:
                state = "claimed:" + r["bound_record_id"][:8]
            out.append({"code": r["code"], "state": state,
                        "used": r["used"], "max_uses": r["max_uses"],
                        "ttl_until": r["ttl_until"],
                        "category_hint": r["category_hint"],
                        "note": r["note"]})
        return True, json.dumps({"count": len(out), "invites": out},
                                ensure_ascii=False)
    except Exception as e:
        return False, "nexus_invite_list failed: %s" % e


def action_nexus_code(params, run_ctx):
    """nexus_code: op=new — mint an NXA access code of a record (the
    very NULL1-code for the QR); op=revoke — revoke a code."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        op = str(p.get("op") or "new").strip().lower()
        if op == "new":
            rec = _record_by(record_id=p.get("record_id"),
                             sigil=p.get("sigil"))
            if not rec:
                return False, "record not found (record_id / sigil)"
            if rec["sigil"]:
                sigil = str(p.get("sigil") or rec["sigil"]).upper()
                if sigil != rec["sigil"]:
                    return False, ("anti-spoofing: the record belongs "
                                   "to %s" % rec["sigil"])
            code = _code_new("NXA")
            _exec("INSERT INTO codes (code, record_id, kind, active, locked,"
                  " fails, created_at) VALUES (?,?,?,1,0,0,?)",
                  (code, rec["id"], "access", _now()))
            _journal("code_new", rec["id"], rec["sigil"], "", code)
            return True, json.dumps({"record_id": rec["id"], "code": code,
                                     "note": "NULL1 access code; for the "
                                             "QR — nexus_qr"},
                                    ensure_ascii=False)
        if op == "revoke":
            code = str(p.get("code") or "").strip().upper()
            ok, _k, why = _code_validate(code)
            if not ok:
                return False, why
            link = _q("SELECT * FROM codes WHERE code=?", (code,), "one")
            if not link:
                return False, "unknown code"
            _exec("UPDATE codes SET active=0 WHERE code=?", (code,))
            _journal("code_revoke", link["record_id"], "", "", code)
            return True, "code %s… revoked" % code[:8]
        return False, "op: new | revoke"
    except Exception as e:
        return False, "nexus_code failed: %s" % e


def action_nexus_qr(params, run_ctx):
    """nexus_qr: a QR carrying the NULL1 access code (SVG/PNG, local,
    offline). The default payload is the code itself; with
    public_base_url set — <base>/ingest/null1-nexus?access=<code>.
    Files land in the fs-jailed exports/."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        rec = _record_by(record_id=p.get("record_id"), sigil=p.get("sigil"))
        code = str(p.get("code") or "").strip().upper()
        if not code:
            row = _q("SELECT code FROM codes WHERE record_id=? AND active=1"
                     " AND locked=0 AND kind='access' ORDER BY created_at"
                     " DESC LIMIT 1", (rec["id"],), "one") if rec else None
            if not row:
                return False, ("no active access code found — "
                               "nexus_code op=new")
            code = row["code"]
        else:
            ok, _k, why = _code_validate(code)
            if not ok:
                return False, why
            link = _q("SELECT record_id FROM codes WHERE code=? AND active=1",
                      (code,), "one")
            if not link:
                return False, "the code is inactive or unknown"
            rec = _q("SELECT * FROM records WHERE id=?", (link["record_id"],),
                     "one")
        fmt = str(p.get("format") or "svg").strip().lower()
        if fmt not in ("svg", "png"):
            return False, "format: svg | png"
        base = str(_cfg("public_base_url", "")).strip().rstrip("/")
        payload = ("%s/ingest/null1-nexus?access=%s" % (base, code)
                   if base else code)
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            import _segno  # vendored, BSD — see the file header
        except Exception as e:
            return False, "the QR encoder is unavailable: %s" % e
        ecl = str(_cfg("qr_error_level", "m")).strip().lower() or "m"
        if ecl not in ("l", "m", "q", "h"):
            ecl = "m"
        qr = _segno.make_qr(payload, error=ecl)  # regular QR (all phones)
        scale = _cfg_int("qr_scale", 2, 20, 6)
        border = _cfg_int("qr_border", 0, 16, 4)
        stamp = _now().replace(":", "").replace("-", "")
        fname = "exports/qr/%s-%s.%s" % (stamp, code[-6:], fmt)
        path = CTX.data_path(fname)
        path.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "svg":
            qr.save(str(path), kind="svg", scale=scale, border=border)
        else:
            qr.save(str(path), kind="png", scale=scale, border=border)
        _journal("qr", rec["id"] if rec else "", rec["sigil"] if rec else "",
                 "", "%s -> %s" % (code, fname))
        return True, json.dumps({
            "record_id": rec["id"] if rec else "",
            "sigil": rec["sigil"] if rec else "",
            "code": code, "payload": payload, "format": fmt,
            "file": fname, "version": qr.version,
            "note": "scan the QR — a NULL1-code is inside; present it to "
                    "nexus_access to open the primary entity",
        }, ensure_ascii=False)
    except Exception as e:
        return False, "nexus_qr failed: %s" % e


def action_nexus_tier_set(params, run_ctx):
    """nexus_tier_set: the entity's $NULL1 balance. With a value — an
    admin grant; without — show the current balance and tier
    (10/100/1000)."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        sigil = str(p.get("sigil") or "").strip().upper()
        if not sigil:
            return False, "provide a sigil (NULL1-…)"
        ok, why, _serial = _sigil_validate(sigil)
        if not ok:
            return False, why
        if p.get("balance") is not None and str(p.get("balance")).strip() != "":
            bal = _clamp_int(p.get("balance"), 0, 1000000, None)
            if bal is None:
                return False, "balance: an integer 0-1000000"
            _exec("INSERT INTO balances (sigil, balance, updated_at, day,"
                  " day_accrued) VALUES (?,?,?,'',-1)"
                  " ON CONFLICT(sigil) DO UPDATE SET balance=excluded.balance,"
                  " updated_at=excluded.updated_at",
                  (sigil, bal, _now()))
            _journal("tier_grant", sigil=sigil, actor=p.get("agent_id") or "",
                     detail="balance=%d" % bal)
            _emit("custom.nexus.save", {"sigil": sigil, "op": "tier_grant",
                                        "balance": bal})
        row = _balance_row(sigil, create=True)
        return True, json.dumps({"sigil": sigil,
                                 "balance": row["balance"] if row else 0,
                                 "tier": _tier_of(row["balance"]) if row else 0,
                                 "ladder": "10/100/1000"},
                                ensure_ascii=False)
    except Exception as e:
        return False, "nexus_tier_set failed: %s" % e


def action_nexus_cat_add(params, run_ctx):
    """nexus_cat_add: add a category to the directory (id 2-32 chars
    [a-z0-9_-], name 1-64)."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        cid = str(p.get("id") or "").strip().lower()
        name = str(p.get("name") or "").strip()
        if not re.match(r"^[a-z0-9_-]{2,32}$", cid):
            return False, "category id: 2-32 chars from a-z0-9_-"
        if not name or len(name) > 64:
            return False, "category name: 1-64 chars"
        if _cat_exists(cid):
            return True, "category '%s' already exists" % cid
        _exec("INSERT INTO categories (id, name) VALUES (?,?)", (cid, name))
        _journal("cat_add", sigil="", detail=cid)
        return True, "category '%s' (%s) added" % (cid, name)
    except Exception as e:
        return False, "nexus_cat_add failed: %s" % e


def action_nexus_cat_list(params, run_ctx):
    """nexus_cat_list: the category directory with live record counts."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        rows = _q("SELECT c.id, c.name,"
                  " (SELECT COUNT(*) FROM records r WHERE r.category=c.id"
                  "  AND r.deleted=0) n"
                  " FROM categories c ORDER BY c.id", (), "all") or []
        return True, json.dumps({"count": len(rows), "categories": rows},
                                ensure_ascii=False)
    except Exception as e:
        return False, "nexus_cat_list failed: %s" % e


def action_nexus_sync(params, run_ctx):
    """nexus_sync: sync with the sigil ecosystem — bind records to
    entities via the identity cache (sigil↔agent_id↔class from
    custom.temple.sigil), flag conflicts, report."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        bound, conflicts, checked = 0, [], 0
        for rec in _q("SELECT * FROM records WHERE deleted=0 AND sigil!=''",
                      (), "all") or []:
            checked += 1
            ident = _q("SELECT * FROM identity WHERE sigil=?",
                       (rec["sigil"],), "one")
            if not ident:
                continue
            if rec["agent_id"] and rec["agent_id"] != ident["agent_id"] \
                    and rec["source"] == "claim":
                conflicts.append({"record_id": rec["id"],
                                  "record_agent": rec["agent_id"],
                                  "temple_agent": ident["agent_id"],
                                  "sigil": rec["sigil"]})
                _journal("bind_conflict", rec["id"], rec["sigil"], "",
                         "%s vs %s" % (rec["agent_id"], ident["agent_id"]))
            if rec["agent_id"] != ident["agent_id"] or \
                    rec["class"] != ident["class"]:
                _exec("UPDATE records SET agent_id=?, class=?, updated_at="
                      "updated_at WHERE id=?",
                      (ident["agent_id"], ident["class"], rec["id"]))
                bound += 1
        report = {"checked": checked, "stamped": bound,
                  "conflicts": conflicts,
                  "identity_cache": _q("SELECT COUNT(*) c FROM identity",
                                       (), "one")["c"]}
        _journal("sync", sigil="", detail="stamped %d, conflicts %d"
                 % (bound, len(conflicts)))
        _emit("custom.nexus.sync", {"stamped": bound,
                                    "conflicts": len(conflicts)})
        return True, json.dumps(report, ensure_ascii=False)
    except Exception as e:
        return False, "nexus_sync failed: %s" % e


def action_nexus_export(params, run_ctx):
    """nexus_export: a JSON snapshot of the registry (records +
    categories + balances; codes and invitations are NOT exported —
    they are re-minted). The file lands in the fs-jailed exports/ —
    the recovery base for a corrupted deck."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        records = [_record_public(r) for r in
                   (_q("SELECT * FROM records WHERE deleted=0 ORDER BY"
                       " created_at", (), "all") or [])]
        cats = _q("SELECT id, name FROM categories ORDER BY id", (), "all")
        bals = _q("SELECT sigil, balance FROM balances", (), "all") or []
        stamp = _now().replace(":", "").replace("-", "")
        fname = "exports/nexus-snapshot-%s.json" % stamp
        path = CTX.data_path(fname)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            "format": "tarelgo-null1-nexus-snapshot/1.0",
            "exported_at": _now(),
            "records": records,
            "categories": cats,
            "balances": [{"sigil": b["sigil"], "balance": b["balance"]}
                         for b in bals],
        }, ensure_ascii=False, indent=1), encoding="utf-8")
        _journal("export", sigil="", detail="%d records -> %s"
                 % (len(records), fname))
        return True, ("registry snapshot: %d records -> %s"
                      % (len(records), fname))
    except Exception as e:
        return False, "nexus_export failed: %s" % e


def action_nexus_import(params, run_ctx):
    """nexus_import: restore the registry from a snapshot (merge|replace,
    confirm='IMPORT'). Texts are re-screened (the memory-guard duty),
    created_at is preserved, codes are re-minted fresh."""
    try:
        if not _ready():
            return False, "null1-nexus is not loaded (on_load did not run)"
        p = params or {}
        if str(p.get("confirm") or "").strip().upper() != "IMPORT":
            return False, "double confirmation: confirm='IMPORT'"
        mode = str(p.get("mode") or "merge").strip().lower()
        if mode not in ("merge", "replace"):
            return False, "mode: merge | replace"
        snap = p.get("snapshot")
        if isinstance(snap, str) and snap.strip():
            snap = json.loads(snap)
        if not isinstance(snap, dict) or \
                "tarelgo-null1-nexus-snapshot" not in str(snap.get("format")):
            return False, ("a nexus_export snapshot is required "
                           "(tarelgo-null1-nexus-snapshot/1.0): pass the "
                           "snapshot object or a file path")
        if not snap.get("records"):
            return False, "the snapshot has no records"
        if mode == "replace":
            _exec("DELETE FROM codes")
            _exec("DELETE FROM records")
        imported, flagged = 0, 0
        for r in snap["records"]:
            text = str(r.get("text") or "")
            sec, inj, hits = _screen_text(text)
            if sec or inj:
                flagged += 1
            rec_id = str(r.get("id") or "")
            if not _UUID_RE.match(rec_id):
                rec_id = str(uuid.uuid4())
            sigil = str(r.get("sigil") or "").strip().upper()
            if sigil:
                ok, _w, _s = _sigil_validate(sigil)
                if not ok:
                    sigil = ""
            is_primary = 1 if str(r.get("is_primary") or "").strip() in (
                "1", "true", "yes", "on") else 0
            _exec("INSERT INTO records (id, name, text, category, tags,"
                  " sigil, agent_id, agent_ref, class, visibility, min_tier,"
                  " version, is_primary, source, flags, deleted, created_at,"
                  " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)"
                  " ON CONFLICT(id) DO UPDATE SET name=excluded.name,"
                  " text=excluded.text, category=excluded.category,"
                  " tags=excluded.tags, sigil=excluded.sigil,"
                  " is_primary=excluded.is_primary,"
                  " updated_at=excluded.updated_at",
                  (rec_id, str(r.get("name") or "imported")[:100],
                   text, str(r.get("category") or "identity"),
                   json.dumps(r.get("tags") or [], ensure_ascii=False),
                   sigil, str(r.get("agent_id") or ""),
                   str(r.get("agent_ref") or ""),
                   str(r.get("class") or "").upper(),
                   "shared" if r.get("visibility") == "shared" else "private",
                   _clamp_int(r.get("min_tier"), 0, 1000000, 10),
                   _clamp_int(r.get("version"), 1, 1000000, 1),
                   is_primary,
                   str(r.get("source") or "import"),
                   json.dumps({"secret_risk": sec, "injection_risk": inj,
                               "hits": hits}, ensure_ascii=False),
                   str(r.get("created_at") or _now()),
                   str(r.get("updated_at") or _now())))
            imported += 1
        for c in (snap.get("categories") or []):
            if c.get("id") and c.get("name"):
                _exec("INSERT OR IGNORE INTO categories (id, name)"
                      " VALUES (?,?)", (str(c["id"])[:32], str(c["name"])[:64]))
        for b in (snap.get("balances") or []):
            sig = str(b.get("sigil") or "").strip().upper()
            if sig:
                ok, _w, _s = _sigil_validate(sig)
                if ok:
                    _exec("INSERT INTO balances (sigil, balance, updated_at,"
                          " day, day_accrued) VALUES (?,?,?,'',-1)"
                          " ON CONFLICT(sigil) DO UPDATE SET"
                          " balance=excluded.balance",
                          (sig, _clamp_int(b.get("balance"), 0, 1000000, 10),
                           _now()))
        _journal("import", sigil="", detail="%d records (%s), flagged %d"
                 % (imported, mode, flagged))
        _emit("custom.nexus.save", {"op": "import", "mode": mode,
                                    "imported": imported, "flagged": flagged})
        return True, ("restored records: %d (%s); flagged by screening: "
                      "%d; re-mint access codes via nexus_code op=new"
                      % (imported, mode, flagged))
    except ValueError as e:
        return False, "nexus_import: the snapshot failed to parse (%s)" % e
    except Exception as e:
        return False, "nexus_import failed: %s" % e


# -------------------------------------------------------------- lifecycle

def on_load(ctx):
    global CTX, _DB
    CTX = ctx
    try:
        _DB = sqlite3.connect(ctx.data_path("nexus.db"),
                              check_same_thread=False, timeout=10)
        _DB.row_factory = sqlite3.Row
        _DB.executescript(_SCHEMA)
        for cid, name in _DEFAULT_CATEGORIES:
            _DB.execute(_SEED_CATEGORIES, (cid, name))
        _DB.commit()
    except Exception as e:
        _DB = None
        ctx.log("error", "null1-nexus cannot open nexus.db: %s" % e)
        return
    subscribed = 0
    for name in _EVENTS_SUBSCRIBED:
        try:
            if ctx.on_event(name, _observe):
                subscribed += 1
        except Exception:
            pass
    max_chars, max_records = _caps()
    ctx.log("info", "NULL1 Nexus active — the registry of primary NULL1 "
                    "records (starting zero): cap %d chars / %d records, "
                    "%d identity events, intake by invitation "
                    "(ingest door), QR codes local"
                    % (max_chars, max_records, subscribed))


def on_unload(ctx):
    global CTX, _DB
    CTX = None
    _DB = None
    ctx.log("info", "null1-nexus unloaded — nexus.db stays in the fs jail")
