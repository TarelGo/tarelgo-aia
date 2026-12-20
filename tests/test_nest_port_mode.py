"""Nest port-mode suite — access WITHOUT any domains (the ТЗ add-on):
several logins, each admin panel on its OWN port of the SAME local IP,
built for SSH port forwarding (`ssh -L 8001:127.0.0.1:8001 user@vps`).

Covers: config defaults, invite accept deep link, /instances port URLs,
the Open redirect staying on the SAME origin (Nest's own /sso + slug
param, no subdomain anywhere), the SSO landing carrying the direct panel
link, proxy fragments skipped, and the subdomain/both modes unchanged.

Run: python3 tests/test_nest_port_mode.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "nest"))
sys.path.insert(0, os.path.join(ROOT, "temple-issuer"))

os.environ["NEST_SSO_KEY"] = "test-sso-key-" + "0123456789abcdef" * 2
os.environ["NEST_ISSUER_KEY"] = "issuer-key-0123456789abcdef"

from fastapi.testclient import TestClient  # noqa: E402

from issuer.main import create_app as issuer_app_factory  # noqa: E402
from nest.main import create_app  # noqa: E402
from nest.proxy import write_all  # noqa: E402

FAILS = []
ISSUER_KEY = "issuer-key-0123456789abcdef"
TMP = tempfile.mkdtemp(prefix="nest-port-")


def check(name, cond, detail=""):
    print(("  OK  " if cond else " FAIL ") + name +
          ((" — " + str(detail)[:220]) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class InProcessIssuer:
    def __init__(self):
        self.app = issuer_app_factory(
            os.path.join(TMP, "issuer.db"), api_key=ISSUER_KEY)
        self.c = TestClient(self.app)
        self.h = {"Authorization": "Bearer " + ISSUER_KEY}

    def issue(self, issuer, cls, agent_id="", workspace="", owner_null1="",
              tga=""):
        r = self.c.post("/issue", headers=self.h,
                        json={"issuer": issuer, "class": cls,
                              "agent_id": agent_id, "workspace": workspace,
                              "owner_null1": owner_null1, "tga": tga})
        j = r.json()
        return j["sigil"], j.get("serial", ""), bool(j.get("created"))


class TestCfg:
    def __init__(self, root, access_mode="port"):
        self._v = dict(
            domain="nest.test", instances_domain="nest.test",
            access_mode=access_mode, bind_ip="127.0.0.1",
            max_instances=5, session_ttl_min=60, sso_jwt_ttl_sec=60,
            magic_ttl_min=15, invite_ttl_hours=24,
            issuer_url="http://127.0.0.1:9100", registration="invite_only",
            cookie_domain="", defaults_memory_max_mb=250,
            defaults_cpu_quota_percent=50, defaults_disk_soft_gb=10,
            instances_root=os.path.join(root, "instances"),
            proxy_dir=os.path.join(root, "proxy"),
            backups_dir=os.path.join(root, "backups"),
            backup_keep_days=14, aia_path="/opt/tarelgo-aia",
            unit_prefix="nest-", port_min=8001, port_max=8099,
            dry_run=True, log_level="ERROR", cookie_secure=False,
            db_path=os.path.join(root, "nest.db"),
            log_file=os.path.join(root, "nest.log"),
            reserved_slugs="admin,api,www,auth,nest,issuer,sso",
            sso_key=os.environ["NEST_SSO_KEY"], issuer_key=ISSUER_KEY,
        )
        self._root = root

    def __getattr__(self, n):
        try:
            return self._v[n]
        except KeyError:
            raise AttributeError(n)

    def get(self, k, d=None):
        return self._v.get(k, d)

    def instance_dir(self, slug):
        return os.path.join(str(self._v["instances_root"]), slug)

    @property
    def data_root(self):
        return str(self._v["db_path"])


def build(access_mode):
    issuer = InProcessIssuer()
    cfg = TestCfg(os.path.join(TMP, access_mode), access_mode)
    from nest.db import NestDB
    from nest.logutil import setup_logger
    nestdb = NestDB(str(cfg.db_path))
    log = setup_logger("nest-port-" + access_mode, level="ERROR")
    app = create_app(cfg=cfg, issuer=issuer, log=log)
    return cfg, nestdb, app, issuer


def setup_admin_and_instance(cfg, app):
    """First admin + one invite accepted -> (client, csrf, accept payload)."""
    c = TestClient(app)
    r = c.post("/setup", json={"login": "root", "password": "root-passw0rd!"})
    assert r.status_code == 200, r.text
    r = c.post("/auth/login", json={"login": "root",
                                    "password": "root-passw0rd!"})
    assert r.status_code == 200, r.text
    me = c.get("/me").json()
    h = {"X-Nest-CSRF": me["csrf"]}
    r = c.post("/invites", json={"slug": "acme", "class": "PLUGIN"},
               headers=h)
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    r = c.post("/invites/%s/accept" % token,
               json={"password": "acme-passw0rd!", "panel_path": "my-room"},
               headers=h)
    assert r.status_code == 200, r.text
    return c, h, r.json()


def main():
    # ------------------------------------------------------------- port mode
    cfg, nestdb, app, _issuer = build("port")
    c, h, acc = setup_admin_and_instance(cfg, app)
    port = acc["port_url"].split(":")[2].split("/")[0]

    check("config defaults: subdomain + 127.0.0.1 (fresh Config)",
          _defaults_ok())
    check("invite accept: url is the PORT deep link (no domain)",
          acc["url"] == acc["port_url"]
          and acc["url"].startswith("http://127.0.0.1:%s/" % port)
          and acc["url"].endswith("/my-room/"), acc["url"])
    check("invite accept: subdomain URL still reported alongside",
          acc["subdomain_url"] == "https://acme.nest.test/", acc)
    check("invite accept: access_mode reported", acc["access_mode"] == "port")

    r = c.get("/instances", headers=h)
    j = r.json()
    row = j["instances"][0]
    check("/instances: port_url + access_mode present",
          row["port_url"].startswith("http://127.0.0.1:%s/" % port)
          and j["access_mode"] == "port", str(j)[:200])

    r = c.post("/instances/acme/open", headers=h)
    j = r.json()
    check("open: redirect stays on the SAME origin (tunnel-friendly)",
          j["redirect"].startswith("http://testserver/sso?token=")
          and "slug=acme" in j["redirect"]
          and "https://" not in j["redirect"], j["redirect"])
    check("open: direct port_url handed back", j["port_url"].startswith(
        "http://127.0.0.1:%s/my-room/" % port), j)

    r = c.get(j["redirect"].replace("http://testserver", ""))
    check("sso landing: JWT accepted via slug query param",
          r.status_code == 200 and "SSO OK" in r.text, r.text[:120])
    check("sso landing: carries the DIRECT panel link (port mode)",
          "127.0.0.1:%s/my-room/" % port in r.text, r.text[:200])

    pdir = str(cfg.proxy_dir)
    fragments = [f for f in os.listdir(pdir)
                 if f.endswith(".caddy") and "README" not in f]
    check("proxy: NO subdomain fragments in port mode", not fragments,
          str(os.listdir(pdir)))
    check("proxy: port-mode README present",
          os.path.exists(os.path.join(pdir, "00-port-mode-README.caddy")))

    env = open(os.path.join(cfg.instances_root, "acme", ".env")).read()
    check(".env still carries AIA_ADMIN_PATH (source of the deep link)",
          "AIA_ADMIN_PATH=my-room" in env)

    # ------------------------------------------------------------- both mode
    cfg2, _db2, app2, _i2 = build("both")
    c2, h2, acc2 = setup_admin_and_instance(cfg2, app2)
    r = c2.post("/instances/acme/open", headers=h2)
    j = r.json()
    check("both mode: open keeps the subdomain SSO redirect",
          j["redirect"].startswith("https://acme.nest.test/sso?token="),
          j["redirect"])
    r = c2.get("/instances", headers=h2)
    row = r.json()["instances"][0]
    check("both mode: /instances shows BOTH urls",
          row["port_url"].startswith("http://127.0.0.1:")
          and row["subdomain_url"] == "https://acme.nest.test/"
          and r.json()["access_mode"] == "both", str(row)[:200])
    pdir2 = str(cfg2.proxy_dir)
    check("both mode: subdomain fragments still written",
          os.path.exists(os.path.join(pdir2, "acme.caddy")),
          str(os.listdir(pdir2)))

    # -------------------------------------------------------- subdomain mode
    cfg3, _db3, app3, _i3 = build("subdomain")
    c3, h3, acc3 = setup_admin_and_instance(cfg3, app3)
    r = c3.post("/instances/acme/open", headers=h3)
    j = r.json()
    check("subdomain mode: behavior unchanged (https redirect, no port_url)",
          j["redirect"].startswith("https://acme.nest.test/sso?token=")
          and "port_url" not in j, str(j)[:200])

    # ------------------------------------------------- stale fragment cleanup
    pdir4 = os.path.join(TMP, "cleanup", "proxy")
    os.makedirs(pdir4, exist_ok=True)
    with open(os.path.join(pdir4, "old.caddy"), "w") as fh:
        fh.write("old.example.com {\n}\n")
    cfg4 = TestCfg(os.path.join(TMP, "cleanup"), "port")
    write_all(cfg4, _quiet_log(), [])
    check("port mode: stale subdomain fragments are cleaned up",
          not os.path.exists(os.path.join(pdir4, "old.caddy")),
          str(os.listdir(pdir4)))

    print()
    if FAILS:
        print("RESULT: %d FAIL(s): %s" % (len(FAILS), ", ".join(FAILS)))
        return 1
    print("RESULT: ALL GREEN — nest port mode")
    return 0


class _QuietLog:
    def info(self, *a, **k):
        pass

    def warning(self, *a, **k):
        pass

    def error(self, *a, **k):
        pass


def _quiet_log():
    return _QuietLog()


def _defaults_ok():
    from nest.config import Config
    c = Config(None)
    return str(c.access_mode) == "subdomain" and str(c.bind_ip) == "127.0.0.1"


if __name__ == "__main__":
    sys.exit(main())
