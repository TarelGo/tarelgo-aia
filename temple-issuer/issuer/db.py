"""issuer.db — the ONE registry of NULL1 sigils (SQLite, WAL, bounded).

Schema follows the Nest spec verbatim (sigils) plus two support tables the
spec implies: ``audit`` (sigil_issued / sigil_resolved / sigil_lookup /
sigil_validate / …) and the idempotency key that makes POST /issue
safe to retry: a repeated issue with the same (issuer, workspace,
agent_id) returns the SAME sigil (UNIQUE index + INSERT OR IGNORE).
"""
import json
import os
import sqlite3
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sigils (
  sigil        TEXT PRIMARY KEY,      -- 'NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C'
  serial       TEXT NOT NULL UNIQUE,  -- 25 symbols Crockford Base32
  class        TEXT NOT NULL,         -- CORE | PLUGIN | OTHER | PRM | HNT | ...
  issuer       TEXT NOT NULL,         -- 'nest' | 'temple:<slug>' | 'core'
  agent_id     TEXT,                  -- local name (when there is one)
  owner_null1  TEXT,                  -- NULL1 of the owner (login/parent)
  workspace    TEXT,                  -- slug of the instance
  tga          TEXT,                  -- TGA code of the node (federation)
  created_at   TEXT NOT NULL,
  active       INTEGER NOT NULL DEFAULT 1,
  idem_key     TEXT UNIQUE            -- issuer|workspace|agent_id (idempotency)
);
CREATE INDEX IF NOT EXISTS idx_owner ON sigils(owner_null1);
CREATE INDEX IF NOT EXISTS idx_workspace ON sigils(workspace);
CREATE INDEX IF NOT EXISTS idx_agent ON sigils(agent_id);

CREATE TABLE IF NOT EXISTS audit (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  ts      TEXT NOT NULL,
  action  TEXT NOT NULL,             -- sigil_issued | sigil_resolved | ...
  actor   TEXT NOT NULL DEFAULT '',  -- who asked (issuer header / ip)
  sigil   TEXT,
  details TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);
"""

# Audit is capped: the registry keeps the last 20k events (the log files
# hold the full history — the DB is the queryable slice, never unbounded).
AUDIT_MAX_ROWS = 20000


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def idem_key(issuer, workspace, agent_id):
    return "%s|%s|%s" % (str(issuer or ""), str(workspace or ""),
                         str(agent_id or ""))


class IssuerDB:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def q(self, sql, args=(), mode="all"):
        cur = self._conn.execute(sql, args)
        if mode == "one":
            return cur.fetchone()
        return cur.fetchall()

    def exec(self, sql, args=()):
        self._conn.execute(sql, args)
        self._conn.commit()

    # ------------------------------------------------------- sigil ops
    def find_by_idem(self, key):
        return self.q("SELECT * FROM sigils WHERE idem_key=?", (key,), "one")

    def find_by_sigil(self, sigil):
        return self.q("SELECT * FROM sigils WHERE sigil=? AND active=1",
                      (str(sigil or "").strip().upper(),), "one")

    def find_by_agent(self, agent_id, workspace=""):
        if workspace:
            return self.q(
                "SELECT * FROM sigils WHERE agent_id=? AND workspace=? "
                "AND active=1 ORDER BY created_at DESC", 
                (str(agent_id), str(workspace)), "one")
        return self.q(
            "SELECT * FROM sigils WHERE agent_id=? AND active=1 "
            "ORDER BY created_at DESC", (str(agent_id),), "one")

    def insert_sigil(self, sigil, serial, cls, issuer, agent_id,
                     owner_null1, workspace, tga, key):
        self.exec(
            "INSERT OR IGNORE INTO sigils (sigil, serial, class, issuer,"
            " agent_id, owner_null1, workspace, tga, created_at, active,"
            " idem_key) VALUES (?,?,?,?,?,?,?,?,?,1,?)",
            (sigil, serial, cls, issuer, agent_id or "", owner_null1 or "",
             workspace or "", tga or "", _now(), key))

    def count_by(self, col):
        rows = self.q(
            "SELECT COALESCE(%s,'-') k, COUNT(*) n FROM sigils WHERE active=1"
            " GROUP BY k ORDER BY n DESC" % col)
        return {r["k"]: r["n"] for r in rows}

    def counts(self):
        return {
            "total": self.q("SELECT COUNT(*) n FROM sigils WHERE active=1",
                            mode="one")["n"],
            "by_class": self.count_by("class"),
            "by_workspace": self.count_by("workspace"),
            "by_issuer": self.count_by("issuer"),
        }

    # ----------------------------------------------------------- audit
    def audit(self, action, actor="", sigil=None, details=""):
        self.exec("INSERT INTO audit (ts, action, actor, sigil, details)"
                  " VALUES (?,?,?,?,?)",
                  (_now(), action, str(actor or ""), sigil,
                   json.dumps(details, ensure_ascii=False)[:400]
                   if not isinstance(details, str) else str(details)[:400]))
        self.q("DELETE FROM audit WHERE id <= (SELECT MAX(id) FROM audit) - ?",
               (AUDIT_MAX_ROWS,))
        self._conn.commit()

    def audit_tail(self, limit=100, action=None):
        if action:
            return self.q("SELECT * FROM audit WHERE action=? "
                          "ORDER BY id DESC LIMIT ?", (action, int(limit)))
        return self.q("SELECT * FROM audit ORDER BY id DESC LIMIT ?",
                      (int(limit),))

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass
