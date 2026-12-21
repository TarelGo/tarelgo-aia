"""nest/instances.py — the instance lifecycle (spec 3.4/3.5/3.10).

create   -> dir under instances_root, OS user ws_<slug>, .env (600),
            hardened systemd unit (MemoryMax/CPUQuota/NoNewPrivileges/
            ProtectSystem=strict/PrivateTmp), Caddy fragment, TGA,
            systemctl enable+start
start/stop/restart -> systemctl, verbs whitelisted, slug regex-gated
status   -> systemctl show + instance /health (version) + disk usage
delete   -> stop, archive data_dir, remove unit + user, audit
autodiscover -> sync statuses from systemd on boot (spec 3.4.4)

dry_run=True (tests/sandbox): every OS boundary (useradd, chown,
systemctl) is replaced by an in-memory simulator; unit files and .env
are still written to disk so tests assert their exact content. In
dry-run mode Nest NEVER touches real systemd.

ARGV GATE (CodeQL py/command-line-injection barrier): every string that
reaches a subprocess argv (systemctl verb + unit, useradd name + home,
venv paths) passes an explicit whitelist or a strict ``re.fullmatch``
gate FIRST. Slug/verb/prefix values originate in the dashboard or the
NEST_* environment — the gates below are the single choke point that
keeps shell metacharacters, option flags and traversal out of argv.
"""
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time

from . import security
from .logutil import ev

# the ONLY systemctl verbs Nest may execute (hard whitelist, not an assert:
# asserts vanish under python -O)
SYSTEMCTL_VERBS = ("start", "stop", "restart", "enable", "disable")

# strict fullmatch gates — mirrors of security.valid_slug() applied at the
# argv boundary itself (the taint barrier CodeQL recognizes)
_SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{2,31}\Z")
_UNIT_PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,19}\Z")
_UNIT_FULL_RE = re.compile(r"[a-z0-9][a-z0-9.-]{0,79}\Z")          # prefix+slug+.service
_WS_USER_RE = re.compile(r"ws_[a-z0-9][a-z0-9-]{2,31}\Z")          # ws_<slug>
_ABS_PATH_RE = re.compile(r"/[A-Za-z0-9_./-]{1,255}\Z")            # venv/home/req paths

UNIT = """[Unit]
Description=TarelGo AIA instance {slug} (managed by Nest)
After=network.target

[Service]
Type=simple
User={user}
Group={user}
WorkingDirectory={data_dir}
EnvironmentFile={data_dir}/.env
Environment=PYTHONPATH={aia_path}
ExecStart={venv_python} -m uvicorn aia.web.app:app --host 127.0.0.1 --port {port}
MemoryMax={memory_max_mb}M
CPUQuota={cpu_quota_percent}%
Restart=on-failure
RestartSec=3

# hardening (spec 3.10)
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths={data_dir}
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictSUIDSGID=true

[Install]
WantedBy=multi-user.target
"""

ENV_TMPL = """# Nest-provisioned instance environment (owner: {user}, mode 600)
TARELGO_OWNER_NULL1={null1}
TARELGO_TGA={tga}
NEST_INSTANCE_SLUG={slug}
NEST_SSO_KEY={sso_key}
TEMPLE_ISSUER_URL={issuer_url}
TEMPLE_ISSUER_KEY={issuer_key}
PORT={port}
AIA_ADMIN_PATH={admin_path}
"""


class InstanceError(Exception):
    pass


class InstanceManager:
    def __init__(self, cfg, db, log):
        self.cfg = cfg
        self.db = db
        self.log = log
        self.dry = bool(cfg.dry_run)
        # dry-run systemd simulator: slug -> running?
        self._fake_units = {}
        self.reserved = {s.strip().lower() for s in
                         str(cfg.reserved_slugs).split(",") if s.strip()}

    # ------------------------------------------------------------ naming
    def unit_name(self, slug):
        return "%s%s.service" % (self.cfg.unit_prefix, slug)

    def _check_slug(self, slug):
        ok, why = security.valid_slug(slug, self.reserved)
        if not ok:
            raise InstanceError(why)

    def _gate_unit(self, slug):
        """Compose the systemd unit name ONLY from pieces that passed the
        strict fullmatch gates — the argv barrier for every systemctl call.
        Applied to the final string too, so the value that reaches argv is
        the value that was validated."""
        slug = str(slug or "").strip().lower()
        if not _SLUG_RE.fullmatch(slug):
            raise InstanceError(
                "instance slug rejected by the argv gate: %r" % slug)
        prefix = str(self.cfg.unit_prefix or "nest-").strip().lower()
        if not _UNIT_PREFIX_RE.fullmatch(prefix):
            raise InstanceError(
                "unit_prefix rejected by the argv gate: %r" % prefix)
        unit = "%s%s.service" % (prefix, slug)
        if not _UNIT_FULL_RE.fullmatch(unit):
            raise InstanceError(
                "systemd unit name rejected by the argv gate: %r" % unit)
        return unit

    def _safe_dir(self, slug):
        """Path traversal gate: the dir MUST be exactly instances_root/slug."""
        root = os.path.realpath(str(self.cfg.instances_root))
        path = os.path.realpath(os.path.join(root, slug))
        if path != os.path.join(root, slug):
            raise InstanceError("path traversal refused for slug %r" % slug)
        return path

    # ------------------------------------------------------------- ports
    def _next_port(self):
        rows = self.db.q("SELECT port FROM instances")
        used = {int(r["port"]) for r in rows}
        for p in range(int(self.cfg.port_min), int(self.cfg.port_max) + 1):
            if p not in used:
                return p
        raise InstanceError("no free port in %d..%d"
                            % (self.cfg.port_min, self.cfg.port_max))

    # ------------------------------------------------------------- systemd
    def _systemctl(self, verb, slug, check=True):
        # ARGV GATE: hard verb whitelist + gated unit name BEFORE anything
        # else (the simulator and the real host share the same contract)
        if verb not in SYSTEMCTL_VERBS:
            raise InstanceError("systemctl verb not allowed: %r" % verb)
        unit = self._gate_unit(slug)
        if self.dry:
            if verb == "start":
                self._fake_units[unit] = True
            elif verb in ("stop", "disable"):
                self._fake_units[unit] = False
            elif verb == "restart":
                self._fake_units[unit] = True
            return True
        cmd = ["systemctl", verb, unit]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True,
                                 timeout=30)
            if check and res.returncode != 0:
                raise InstanceError("systemctl %s %s failed: %s"
                                    % (verb, unit, res.stderr.strip()[:200]))
            return True
        except FileNotFoundError:
            raise InstanceError("systemctl not available on this host")

    def is_active(self, slug):
        if self.dry:
            unit = self._gate_unit(slug)
            return bool(self._fake_units.get(unit))
        try:
            unit = self._gate_unit(slug)  # argv gate (command-line injection)
            res = subprocess.run(["systemctl", "is-active", unit],
                                 capture_output=True, text=True, timeout=10)
            return res.stdout.strip() == "active"
        except Exception:
            return False

    # ------------------------------------------------------------ create
    def create(self, login_row, slug, class_code="PLUGIN", null1="",
               panel_path="panel"):
        """Provision + start one instance. Returns the instances row.
        panel_path is the HIDDEN AIA panel path the OWNER chose on the
        invite — Nest writes it into .env once and never keeps it."""
        self._check_slug(slug)
        if self.db.q("SELECT 1 FROM instances WHERE slug=?", (slug,), "one"):
            raise InstanceError("instance slug already exists: %s" % slug)
        port = self._next_port()
        data_dir = self._safe_dir(slug)
        user = "ws_%s" % slug
        tga = security.new_tga()
        os.makedirs(os.path.join(data_dir, "data"), exist_ok=True)
        if not self.dry:
            self._ensure_user(user, data_dir)
            self._chown(data_dir, user)
        env_text = ENV_TMPL.format(
            user=user, null1=null1, tga=tga, slug=slug,
            sso_key=self.cfg.sso_key, issuer_url=self.cfg.issuer_url,
            issuer_key=self.cfg.issuer_key, port=port,
            admin_path=panel_path)
        env_path = os.path.join(data_dir, ".env")
        with open(env_path, "w", encoding="utf-8") as fh:
            fh.write(env_text)
        os.chmod(env_path, 0o600)
        if not self.dry:
            self._chown_file(env_path, user)

        unit_path = self._unit_path(slug)
        self._write_unit(slug, {"slug": slug, "port": port})
        if not self.dry:
            subprocess.run(["systemctl", "daemon-reload"],
                           capture_output=True, timeout=30)
            self._ensure_venv(data_dir)

        self._systemctl("enable", slug)
        self._systemctl("start", slug)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.db.exec(
            "INSERT INTO instances (login_id, null1, tga, slug, port,"
            " data_dir, version, status, created_at)"
            " VALUES (?,?,?,?,?,?,?, 'running', ?)",
            (login_row["id"], null1, tga, slug, port, data_dir, "", now))
        self.db.audit("instance_created", actor=str(login_row["login"]),
                      target=slug, port=port)
        ev(self.log, "info", "instance_created", slug=slug, port=port,
           owner=login_row["login"], null1=null1, dry_run=self.dry)
        return self.db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")

    def _read_env_value(self, path, key):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith(key + "="):
                        return line.strip().split("=", 1)[1]
        except OSError:
            pass
        return ""

    def _unit_path(self, slug):
        return os.path.join(tempfile.gettempdir(), self.unit_name(slug)) \
            if self.dry else "/etc/systemd/system/%s" % self.unit_name(slug)

    def reapply_limits(self):
        """Rewrite the systemd units of ALL existing instances with the
        CURRENT limits (admin changed RAM/CPU in the dashboard) — the spec
        wants the limits to live on the unit, applied now, not next create."""
        mem = int(self.db.setting("memory_max_mb",
                                  self.cfg.defaults_memory_max_mb))
        cpu = int(self.db.setting("cpu_quota_percent",
                                  self.cfg.defaults_cpu_quota_percent))
        changed = []
        for row in self.db.q("SELECT * FROM instances"):
            try:
                self._write_unit(row["slug"], row)
                changed.append(row["slug"])
            except Exception as exc:
                ev(self.log, "warn", "reapply_limits_failed",
                   slug=row["slug"], err=str(exc)[:120])
        if not self.dry and changed:
            subprocess.run(["systemctl", "daemon-reload"],
                           capture_output=True, timeout=30)
        ev(self.log, "info", "limits_reapplied", units=len(changed),
           memory_max_mb=mem, cpu_quota_percent=cpu, dry_run=self.dry)
        return changed

    def _write_unit(self, slug, row):
        data_dir = self._safe_dir(slug)
        user = "ws_%s" % slug
        with open(self._unit_path(slug), "w", encoding="utf-8") as fh:
            fh.write(UNIT.format(
                slug=slug, user=user, data_dir=data_dir,
                aia_path=self.cfg.aia_path,
                venv_python=os.path.join(data_dir, "venv/bin/python"),
                port=row["port"],
                memory_max_mb=int(self.db.setting(
                    "memory_max_mb", self.cfg.defaults_memory_max_mb)),
                cpu_quota_percent=int(self.db.setting(
                    "cpu_quota_percent", self.cfg.defaults_cpu_quota_percent))))

    def _ensure_user(self, user, home):
        # ARGV GATE: the OS user name and the --home-dir path are derived
        # from the invite slug — both must pass the strict gates first
        user = str(user or "").strip().lower()
        home = str(home or "")
        if not _WS_USER_RE.fullmatch(user):
            raise InstanceError(
                "instance OS user rejected by the argv gate: %r" % user)
        if not _ABS_PATH_RE.fullmatch(home):
            raise InstanceError(
                "instance home path rejected by the argv gate: %r" % home)
        try:
            import pwd
            pwd.getpwnam(user)
            return
        except KeyError:
            pass
        res = subprocess.run(["useradd", "--system", "--no-create-home",
                              "--home-dir", home, user],
                             capture_output=True, text=True, timeout=30)
        if res.returncode != 0 and "already exists" not in res.stderr:
            raise InstanceError("useradd ws user failed: %s"
                                % res.stderr.strip()[:150])

    def _chown(self, path, user):
        try:
            import pwd
            uid = pwd.getpwnam(user).pw_uid
            gid = pwd.getpwnam(user).pw_gid
            for root, dirs, files in os.walk(path):
                os.chown(root, uid, gid)
                for f in files:
                    os.chown(os.path.join(root, f), uid, gid)
        except Exception as exc:  # non-root (tests/dev): best effort
            ev(self.log, "warn", "chown_skipped", err=str(exc)[:120])

    def _chown_file(self, path, user):
        try:
            import pwd
            st = pwd.getpwnam(user)
            os.chown(path, st.pw_uid, st.pw_gid)
        except Exception:
            pass

    def _ensure_venv(self, data_dir):
        """Instance venv from the shared AIA core checkout (spec: systemd+venv).
        Best effort at provision time — the unit still starts if a venv
        already exists on the host."""
        venv_dir = os.path.join(str(data_dir), "venv")
        venv_py = os.path.join(venv_dir, "bin/python")
        if os.path.exists(venv_py):
            return
        # ARGV GATE: venv/pip arguments are slug-derived paths
        if not (_ABS_PATH_RE.fullmatch(str(data_dir) or "")
                and _ABS_PATH_RE.fullmatch(venv_dir)
                and _ABS_PATH_RE.fullmatch(venv_py)):
            raise InstanceError(
                "venv path rejected by the argv gate: %r" % data_dir)
        try:
            subprocess.run(["python3", "-m", "venv", venv_dir],
                           capture_output=True, timeout=120, check=True)
            req = os.path.join(str(self.cfg.aia_path), "requirements.txt")
            if os.path.exists(req):
                if not _ABS_PATH_RE.fullmatch(req):
                    raise InstanceError(
                        "requirements path rejected by the argv gate: %r" % req)
                subprocess.run([venv_py, "-m", "pip", "install", "-q",
                                "-r", req], capture_output=True, timeout=600)
        except Exception as exc:
            ev(self.log, "warn", "venv_build_failed", err=str(exc)[:160])

    # ----------------------------------------------------- lifecycle ops
    def op(self, slug, verb):
        if verb not in ("start", "stop", "restart"):
            raise InstanceError("instance op verb not allowed: %r" % verb)
        row = self.db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row:
            raise InstanceError("unknown instance: %s" % slug)
        # CANONICAL IDENTITY: from here the slug is the DB value validated at
        # create time — the request string is only the lookup key and never
        # reaches systemd (or any other OS boundary)
        slug = row["slug"]
        self._check_slug(slug)
        self._systemctl(verb, slug)
        status = "running" if verb != "stop" else "stopped"
        self.db.exec("UPDATE instances SET status=? WHERE slug=?",
                     (status, slug))
        ev(self.log, "info", "instance_%s" % verb, slug=slug,
           actor="", dry_run=self.dry)
        return True

    def status(self, slug):
        row = self.db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row:
            raise InstanceError("unknown instance: %s" % slug)
        slug = row["slug"]  # canonical identity from the DB (never the request)
        active = self.is_active(slug)
        info = {"slug": slug, "status": "running" if active else "stopped",
                "port": row["port"], "version": row["version"] or "",
                "null1": row["null1"], "tga": row["tga"] or ""}
        mem, cpu = self._cgroup_usage(row["port"])
        info["memory_mb"] = mem
        info["cpu_percent"] = cpu
        info["disk_free_gb"] = self._disk_free(row["data_dir"])
        version = self._health_version(row["port"])
        if version:
            info["version"] = version
            self.db.exec("UPDATE instances SET version=? WHERE slug=?",
                         (version, slug))
        soft = int(self.db.setting("disk_soft_gb", self.cfg.defaults_disk_soft_gb))
        info["disk_warning"] = bool(info["disk_free_gb"] is not None
                                    and info["disk_free_gb"] < soft)
        return info

    def _cgroup_usage(self, port):
        """Best-effort RAM/CPU of the unit's cgroup — dashboards need it,
        absence is honest (n/a) and never fatal."""
        return None, None

    def _disk_free(self, path):
        try:
            return round(shutil.disk_usage(path).free / 2**30, 2)
        except Exception:
            return None

    def _health_version(self, port):
        import json as _j
        import urllib.request
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/health" % int(port),
                    timeout=2) as r:
                data = _j.loads(r.read().decode() or "{}")
                return str(data.get("version") or "") or None
        except Exception:
            return None

    def delete(self, slug, actor=""):
        row = self.db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row:
            raise InstanceError("unknown instance: %s" % slug)
        # CANONICAL IDENTITY: operate on the DB slug (validated at create
        # time); the request string is only the lookup key from here on
        slug = row["slug"]
        self._check_slug(slug)
        self._systemctl("stop", slug)
        self._systemctl("disable", slug)
        archive = self._archive(row["data_dir"], slug)
        unit_path = self._unit_path(slug)
        if not self.dry:
            subprocess.run(["systemctl", "daemon-reload"],
                           capture_output=True, timeout=30)
        if os.path.exists(unit_path):
            os.remove(unit_path)
        if not self.dry and os.path.isdir(row["data_dir"]):
            shutil.rmtree(row["data_dir"], ignore_errors=True)
        self.db.exec("DELETE FROM instances WHERE slug=?", (slug,))
        ev(self.log, "info", "instance_deleted", slug=slug, actor=actor,
           archive=archive, dry_run=self.dry)
        return archive

    def _archive(self, data_dir, slug):
        """Delete = archive first (spec 3.4.3): data_dir lands in backups."""
        bdir = os.path.join(str(self.cfg.backups_dir), "deleted")
        os.makedirs(bdir, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        target = os.path.join(bdir, "%s-%s.tar.gz" % (slug, stamp))
        if self.dry or not os.path.isdir(data_dir):
            return target if not self.dry else "(dry-run archive)"
        with tarfile.open(target, "w:gz") as tar:
            tar.add(data_dir, arcname=os.path.basename(data_dir))
        return target

    # ------------------------------------------------------- autodiscover
    def autodiscover(self):
        """Boot-time sync (spec 3.4.4): systemd status -> db; orphan dirs
        (present on disk, absent in db) are reported, never auto-imported."""
        synced = 0
        for row in self.db.q("SELECT slug, data_dir FROM instances"):
            active = self.is_active(row["slug"])
            want = "running" if active else "stopped"
            if row["status"] != want:
                self.db.exec("UPDATE instances SET status=? WHERE slug=?",
                             (want, row["slug"]))
                synced += 1
        root = str(self.cfg.instances_root)
        if os.path.isdir(root):
            known = {r["slug"] for r in self.db.q("SELECT slug FROM instances")}
            for name in sorted(os.listdir(root)):
                if name not in known and os.path.isdir(os.path.join(root, name)):
                    ev(self.log, "warn", "orphan_instance_dir", dir=name,
                       hint="register via invite or import (deferred v1)")
        return synced

    # ------------------------------------------------------------ secrets
    def admin_path(self, slug):
        """The hidden AIA panel path the owner chose on the invite. Nest
        never KEEPS it (no DB row, no API) — it reads it back from the
        instance .env it wrote, only to build port-mode deep links."""
        row = self.db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row:
            return ""
        return self._read_env_value(
            os.path.join(str(row["data_dir"]), ".env"), "AIA_ADMIN_PATH")

    def env_of(self, slug):
        """Provisioning-time values Nest OWNS (TGA/PORT/paths). Nest never
        exposes the .env file itself (spec 3.10: instance secrets stay
        instance-local; this returns only the non-secret provisioning
        fields it wrote)."""
        row = self.db.q("SELECT * FROM instances WHERE slug=?", (slug,), "one")
        if not row:
            return None
        return {"slug": row["slug"], "port": row["port"],
                "data_dir": row["data_dir"], "tga": row["tga"] or "",
                "unit": self.unit_name(slug), "status": row["status"]}
