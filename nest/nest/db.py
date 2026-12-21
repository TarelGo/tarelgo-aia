"""nest/db.py — SQLite for the control plane (WAL, bounded, per the spec).

Tables from the spec verbatim: logins, instances, invites, magic_links,
sessions, settings. Plus the support tables the spec implies: audit (every
Nest action), jtis (SSO one-time jti ledger) and auth_throttle (rate
limit / lockout, durable across restarts).
"""
import json
import os
import sqlite3
import time

_SCHEMA = """
CREATE TABLE IF NOT EXISTS logins (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  login         TEXT UNIQUE NOT NULL,
  slug          TEXT UNIQUE NOT NULL,
  password_hash TEXT NOT NULL,
  null1         TEXT UNIQUE NOT NULL,
  role          TEXT NOT NULL DEFAULT 'owner',
  is_admin      INTEGER NOT NULL DEFAULT 0,
  must_change   INTEGER NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL,
  active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS instances (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  login_id      INTEGER NOT NULL REFERENCES logins(id),
  null1         TEXT NOT NULL,
  tga           TEXT,
  slug          TEXT UNIQUE NOT NULL,
  port          INTEGER UNIQUE NOT NULL,
  data_dir      TEXT NOT NULL,
  version       TEXT,
  status        TEXT NOT NULL DEFAULT 'stopped',
  pid           INTEGER,
  created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS invites (
  token      TEXT PRIMARY KEY,
  slug       TEXT NOT NULL,
  class      TEXT NOT NULL DEFAULT 'PLUGIN',
  ttl_hours  INTEGER NOT NULL DEFAULT 24,
  created_by INTEGER NOT NULL REFERENCES logins(id),
  used_at    TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS magic_links (
  token      TEXT PRIMARY KEY,
  login_id   INTEGER NOT NULL REFERENCES logins(id),
  purpose    TEXT NOT NULL DEFAULT 'login',   -- login | reset
  ttl_minutes INTEGER NOT NULL DEFAULT 15,
  used_at    TEXT,
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  token      TEXT PRIMARY KEY,
  login_id   INTEGER NOT NULL REFERENCES logins(id),
  csrf       TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL                -- JSON: limits RAM/CPU, max_instances...
);

CREATE TABLE IF NOT EXISTS audit (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  ts      TEXT NOT NULL,
  action  TEXT NOT NULL,             -- login_ok | invite_created | instance_start ...
  actor   TEXT NOT NULL DEFAULT '',
  ip      TEXT NOT NULL DEFAULT '',
  target  TEXT NOT NULL DEFAULT '',
  details TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit(ts);

CREATE TABLE IF NOT EXISTS jtis (     -- SSO: one JWT = one landing, ever
  jti  TEXT PRIMARY KEY,
  slug TEXT NOT NULL DEFAULT '',
  sub  TEXT NOT NULL DEFAULT '',
  exp  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS auth_throttle (
  key          TEXT PRIMARY KEY,     -- ip:1.2.3.4 | login:acme
  fails        INTEGER NOT NULL DEFAULT 0,
  window_start TEXT NOT NULL DEFAULT '',
  locked_until TEXT NOT NULL DEFAULT ''
);
"""

AUDIT_MAX_ROWS = 20000


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _epoch():
    return int(time.time())


class NestDB:
    def __init__(self, path):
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

    # ------------------------------------------------------------ audit
    def audit(self, action, actor="", ip="", target="", details="", **extra):
        if extra:
            details = dict(details) if isinstance(details, dict) else \
                {"details": details}
            details.update(extra)
        if not isinstance(details, str):
            details = json.dumps(details, ensure_ascii=False)
        self.exec(
            "INSERT INTO audit (ts, action, actor, ip, target, details)"
            " VALUES (?,?,?,?,?,?)",
            (_now(), action, str(actor or ""), str(ip or ""),
             str(target or ""), str(details)[:400]))
        self.q("DELETE FROM audit WHERE id <= (SELECT MAX(id) FROM audit) - ?",
               (AUDIT_MAX_ROWS,))
        self._conn.commit()

    def audit_tail(self, limit=100, action=None, actor=None):
        sql, args = "SELECT * FROM audit WHERE 1=1", []
        if action:
            sql += " AND action=?"
            args.append(action)
        if actor:
            sql += " AND actor=?"
            args.append(actor)
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(int(limit))
        return self.q(sql, tuple(args))

    # --------------------------------------------------------- settings
    def setting(self, key, default=None):
        row = self.q("SELECT value FROM settings WHERE key=?", (key,), "one")
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return row["value"]

    def set_setting(self, key, value):
        self.exec("INSERT INTO settings (key, value) VALUES (?,?) "
                  "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, json.dumps(value, ensure_ascii=False)))

    # ------------------------------------------------------------- jtis
    def jti_consume(self, jti, slug, sub, exp_epoch):
        """Returns True once per jti; prunes expired marks opportunistically."""
        self.q("DELETE FROM jtis WHERE exp < ?", (_epoch(),))
        try:
            self.exec("INSERT INTO jtis (jti, slug, sub, exp) VALUES (?,?,?,?)",
                      (jti, slug, sub, int(exp_epoch)))
            return True
        except sqlite3.IntegrityError:
            return False

    # ---------------------------------------------------------- throttle
    def throttle(self, key, max_fails, window_sec, lock_sec):
        """Returns (allowed: bool, locked_remaining_sec). Counted + durable."""
        now = _epoch()
        row = self.q("SELECT * FROM auth_throttle WHERE key=?", (key,), "one")
        if row and row["locked_until"]:
            left = int(row["locked_until"]) - now
            if left > 0:
                return False, left
            self.exec("DELETE FROM auth_throttle WHERE key=?", (key,))
            row = None
        if row and row["window_start"] and \
                now - int(row["window_start"]) > window_sec:
            self.exec("DELETE FROM auth_throttle WHERE key=?", (key,))
            row = None
        return True, 0

    def throttle_fail(self, key, max_fails, window_sec, lock_sec):
        now = _epoch()
        row = self.q("SELECT * FROM auth_throttle WHERE key=?", (key,), "one")
        if not row or not row["window_start"] or \
                now - int(row["window_start"]) > window_sec:
            self.exec("INSERT INTO auth_throttle (key, fails, window_start) "
                      "VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET "
                      "fails=1, window_start=excluded.window_start, "
                      "locked_until=''", (key, str(now)))
            return
        fails = int(row["fails"]) + 1
        locked = str(now + lock_sec) if fails >= max_fails else ""
        self.exec("UPDATE auth_throttle SET fails=?, locked_until=? WHERE key=?",
                  (fails, locked, key))

    def throttle_ok(self, key):
        self.exec("DELETE FROM auth_throttle WHERE key=?", (key,))

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass
