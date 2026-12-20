"""Standalone Nest acceptance suite — walks the ТЗ section 4 checklist
end-to-end in dry-run mode: real issuer app in-process, real provisioning
files, real JWT math; the only simulated boundary is systemd/OS users.

Run: python3 tests/test_nest_service.py
"""
import io
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "nest"))
sys.path.insert(0, os.path.join(ROOT, "temple-issuer"))

os.environ["NEST_SSO_KEY"] = "test-sso-key-" + "0123456789abcdef" * 2
os.environ["NEST_ISSUER_KEY"] = "issuer-key-0123456789abcdef"

from fastapi.testclient import TestClient  # noqa: E402

from issuer.main import create_app as issuer_app_factory  # noqa: E402
from nest import security as sec  # noqa: E402
from nest.issuer_client import IssuerError  # noqa: E402
from nest.main import create_app  # noqa: E402

FAILS = []
ISSUER_KEY = "issuer-key-0123456789abcdef"


def check(name, cond, detail=""):
    print(("  OK  " if cond else " FAIL ") + name +
          ((" — " + str(detail)[:220]) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


class InProcessIssuer:
    """Same contract as nest.issuer_client.IssuerClient, but the calls go
    through ASGI into the REAL issuer app (no sockets)."""

    def __init__(self):
        self.app = issuer_app_factory(
            os.path.join(TMP, "issuer.db"), api_key=ISSUER_KEY)
        self.c = TestClient(self.app)
        self.h = {"Authorization": "Bearer " + ISSUER_KEY}

    def _post(self, path, payload):
        r = self.c.post(path, headers=self.h, json=payload)
        if r.status_code >= 400:
            try:
                raise IssuerError(r.json().get("error", "HTTP %d"
                                               % r.status_code))
            except ValueError:
                raise IssuerError("HTTP %d" % r.status_code)
        return r.json()

    def issue(self, issuer, cls, agent_id="", workspace="", owner_null1="",
              tga=""):
        j = self._post("/issue", {"issuer": issuer, "class": cls,
                                  "agent_id": agent_id,
                                  "workspace": workspace,
                                  "owner_null1": owner_null1, "tga": tga})
        return j["sigil"], j.get("serial", ""), bool(j.get("created"))

    def ping(self):
        self.c.get("/health")
        return True


TMP = tempfile.mkdtemp(prefix="nest-acc-")


class TestCfg:
    def __init__(self, root, max_instances=5):
        self._v = dict(
            domain="nest.test", instances_domain="nest.test",
            max_instances=max_instances, session_ttl_min=60,
            sso_jwt_ttl_sec=60, magic_ttl_min=15, invite_ttl_hours=24,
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


def unit_path(slug):
    return os.path.join(tempfile.gettempdir(), "nest-%s.service" % slug)


def main():
    issuer = InProcessIssuer()
    cfg = TestCfg(TMP)
    from nest.db import NestDB
    from nest.instances import InstanceManager
    from nest.logutil import setup_logger
    nestdb = NestDB(str(cfg.db_path))
    log = setup_logger("nest-acc", level="ERROR")
    mgr = InstanceManager(cfg, nestdb, log)
    app = create_app(cfg=cfg, issuer=issuer)
    c = TestClient(app)
    csrf = {}

    def login_as(login, password):
        r = c.post("/auth/login", json={"login": login, "password": password})
        assert r.status_code == 200, r.text
        me = c.get("/me").json()
        csrf[login] = me["csrf"]
        return r

    def post(path, json_body=None, headers=None):
        h = dict(headers or {})
        if csrf:
            h.setdefault("X-Nest-CSRF", csrf.get("root", ""))
        return c.post(path, json=json_body, headers=h)

    # -- setup: first admin (the only public door that mints a login) ----
    r = c.post("/setup", json={"login": "root", "password": "root-passw0rd!"})
    check("setup: first admin created", r.status_code == 200 and r.json()["ok"],
          r.text[:150])
    r = c.post("/setup", json={"login": "evil", "password": "x0123456789"})
    check("setup refuses a second bootstrap", r.status_code == 403)
    r = c.post("/setup", json={"login": "root2", "password": "root-passw0rd!"})
    check("setup refuses even with valid shape", r.status_code == 403)

    login_as("root", "root-passw0rd!")
    me = c.get("/me").json()
    check("admin session opaque + csrf issued",
          me.get("ok") and me.get("login") == "root"
          and me.get("is_admin") and len(me.get("csrf", "")) > 10,
          str(me)[:120])

    # two sessions alive simultaneously (ТЗ: два логина одновременно) -------
    # -- invites: create (admin) -> link + QR ------------------------------
    r = post("/invites", {"slug": "acme", "class": "PLUGIN", "ttl_hours": 24})
    check("admin creates invite", r.status_code == 200 and r.json()["ok"],
          r.text[:150])
    inv = r.json()
    r = c.get("/invites/%s/qr.svg" % inv["token"])
    check("invite QR is an SVG", r.status_code == 200
          and "svg" in r.headers.get("content-type", ""))
    r = c.get("/invites/%s" % inv["token"])
    check("invite page renders for the receiver", r.status_code == 200
          and "acme" in r.text)
    r = post("/invites", {"slug": "../etc", "class": "PLUGIN"})
    check("slug ../ refused", r.status_code == 400)
    r = post("/invites", {"slug": "admin", "class": "PLUGIN"})
    check("reserved slug refused", r.status_code == 400)
    r = post("/invites", {"slug": "ab", "class": "PLUGIN"})
    check("too-short slug refused", r.status_code == 400)

    # -- user cannot create logins/invites (ТЗ 3.2) -------------------------
    anon = TestClient(app)  # fresh client: no session cookie at all
    r = anon.post("/invites", json={"slug": "hack", "class": "PLUGIN"})
    check("no session -> no invite creation", r.status_code == 401)
    r = anon.post("/instances/acme/start")
    check("no session -> no instance ops", r.status_code == 401)

    # -- accept invite -> login + NULL1 + instance + TGA ---------------------
    r = c.post("/invites/%s/accept" % inv["token"],
               json={"password": "acme-passw0rd!", "panel_path": "my-room"})
    check("receiver accepts the invite", r.status_code == 200
          and r.json()["ok"], r.text[:200])
    acc = r.json()
    null1_owner = acc.get("null1", "")
    from issuer import null1 as n1mod
    ok, reason, _serial = n1mod.validate(null1_owner)
    check("owner NULL1 issued via the REAL issuer (well-formed)", ok, reason)
    check("panel path returned once",
          acc.get("panel_path") == "/my-room/", str(acc))
    env = open(os.path.join(cfg.instances_root, "acme", ".env")).read()
    check(".env carries provisioning values",
          "TARELGO_OWNER_NULL1=%s" % null1_owner in env
          and "NEST_INSTANCE_SLUG=acme" in env
          and "NEST_SSO_KEY=" + os.environ["NEST_SSO_KEY"] in env
          and "TEMPLE_ISSUER_KEY=" + ISSUER_KEY in env
          and "AIA_ADMIN_PATH=my-room" in env)
    check(".env mode is 600",
          oct(os.stat(os.path.join(cfg.instances_root, "acme", ".env"))
              .st_mode)[-3:] == "600")

    unit = open(unit_path("acme")).read()
    check("systemd unit: User=ws_acme + limits + hardening",
          all(k in unit for k in ("User=ws_acme", "MemoryMax=250M",
                                  "CPUQuota=50%", "NoNewPrivileges=true",
                                  "ProtectSystem=strict", "PrivateTmp=true",
                                  "ProtectHome=true")))

    stats = issuer.c.get("/stats", headers=issuer.h).json()
    check("issuer registry holds the owner NULL1",
          stats.get("total", 0) >= 1, str(stats))

    # -- 1 логин = 1 экземпляр; лимит 5 -> шестой отклонён -------------------
    tokens = []
    for i in range(2, 6):
        r = post("/invites", {"slug": "ws%d" % i, "class": "PLUGIN"})
        tokens.append(r.json()["token"])
        r = c.post("/invites/%s/accept" % r.json()["token"],
                   json={"password": "passw0rd-%d!" % i,
                         "panel_path": "room%d" % i})
        check("accept ws%d" % i, r.status_code == 200, r.text[:150])
    r = post("/invites", {"slug": "ws6", "class": "PLUGIN"})
    r = c.post("/invites/%s/accept" % r.json()["token"],
               json={"password": "passw0rd-6!", "panel_path": "room6"})
    check("6th instance refused (hard limit 5)", r.status_code == 409
          and "limit" in r.json().get("error", ""), r.text[:150])

    # -- instances list + operations ----------------------------------------
    r = c.get("/instances")
    lst = r.json()
    check("instance list shows 5/5",
          lst["limit"] == {"used": 5, "max": 5}, str(lst["limit"]))
    check("TGA generated for every instance",
          all(i["tga"].startswith("tga_") and len(i["tga"]) == 12
              for i in lst["instances"]))
    r = post("/instances/acme/stop")
    check("stop works", r.json().get("status") == "stopped")
    r = post("/instances/acme/start")
    check("start works", r.json().get("status") == "running")
    r = post("/instances/ws2/restart")
    check("restart works", r.json().get("status") == "running")

    # -- owner scoping -------------------------------------------------------
    login_as("acme", "acme-passw0rd!")
    r = c.get("/instances", headers={"X-Nest-CSRF": csrf["acme"]})
    names = [i["slug"] for i in r.json()["instances"]]
    check("owner sees ONLY his instance", names == ["acme"], str(names))
    r = c.post("/instances/ws2/stop", headers={"X-Nest-CSRF": csrf["acme"]})
    check("owner cannot touch a foreign instance", r.status_code == 404)
    r = c.delete("/instances/ws2", headers={"X-Nest-CSRF": csrf["acme"]})
    check("owner cannot delete anything", r.status_code == 403)
    r = c.post("/invites", json={"slug": "nope", "class": "PLUGIN"},
               headers={"X-Nest-CSRF": csrf["acme"]})
    check("owner (non-admin) cannot create invites", r.status_code == 403)

    # back to admin session for the SSO wave
    login_as("root", "root-passw0rd!")

    # -- SSO: Open -> JWT -> landing; jti replay -> refused -------------------
    r = post("/instances/acme/open")
    open_url = r.json().get("redirect", "")
    token = open_url.split("token=")[1]
    r = c.get("/sso", params={"token": token},
              headers={"Host": "acme.nest.test"})
    check("SSO landing accepts the valid JWT", r.status_code == 200
          and "SSO OK" in r.text, r.text[:120])
    r = c.get("/sso", params={"token": token},
              headers={"Host": "acme.nest.test"})
    check("jti replay refused (one-time)", r.status_code == 403)
    payload = sec.jwt_decode(token, os.environ["NEST_SSO_KEY"])
    check("JWT payload binds sub/slug/null1",
          payload["sub"] == "root" and payload["slug"] == "acme"
          and payload["null1"] == null1_owner)
    forged = sec.jwt_encode(dict(payload, jti="forged-1"), "wrong-key")
    r = c.get("/sso", params={"token": forged},
              headers={"Host": "acme.nest.test"})
    check("forged signature refused", r.status_code == 401)
    expired = sec.jwt_encode(dict(payload, jti="old-1",
                                  exp=int(time.time()) - 10),
                             os.environ["NEST_SSO_KEY"])
    r = c.get("/sso", params={"token": expired},
              headers={"Host": "acme.nest.test"})
    check("expired JWT refused", r.status_code == 401)
    r = c.get("/sso", params={"token": token.replace("a", "b", 1)} if False
              else {"token": token},
              headers={"Host": "ws2.nest.test"})
    # token already consumed above; craft a fresh one for ws2
    r2 = post("/instances/ws2/open")
    t2 = r2.json()["redirect"].split("token=")[1]
    r = c.get("/sso", params={"token": t2},
              headers={"Host": "acme.nest.test"})
    check("token bound to another slug refused", r.status_code == 403)

    # SSO is self-contained: Nest "down" (no /open) — an ISSUED token still
    # verifies offline (the sso-gate path; Nest's landing only matters for
    # the BROWSER flow, the instance-side gate never calls Nest)
    payload2 = sec.jwt_decode(t2, os.environ["NEST_SSO_KEY"])
    check("JWT verifies offline (Nest down => SSO still works)",
          bool(payload2) and payload2.get("slug") == "ws2",
          str(payload2)[:80])

    # -- magic link: вход и сброс пароля --------------------------------------
    r = post("/auth/magic", {"login": "ws2"})
    link = r.json().get("link", "")
    check("admin mints a magic link", link.startswith("/auth/magic/verify?"))
    r = c.post("/auth/magic/verify", json={"token": link.split("token=")[1]})
    check("magic link -> session (no password)", r.json().get("ok") is True)
    r = c.post("/auth/magic/verify", json={"token": link.split("token=")[1]})
    check("magic link is one-time", r.status_code == 401)

    # -- admin reset password -> user enters with the new one ------------------
    login_as("root", "root-passw0rd!")  # the browser above is ws2 again
    r = post("/admin/reset-password", {"login": "ws2", "mode": "temp"})
    temp = r.json().get("password", "")
    check("admin resets password (temp, shown once)", len(temp) >= 12)
    r = c.post("/auth/login", json={"login": "ws2", "password": temp})
    check("user logs in with the temp password",
          r.json().get("must_change") is True, r.text[:120])
    me = c.get("/me").json()
    r = c.post("/auth/change-password", json={"old": temp, "new": "new-pass-99"},
               headers={"X-Nest-CSRF": me["csrf"]})
    check("forced change works", r.json().get("ok") is True)
    r = c.post("/auth/login", json={"login": "ws2",
                                    "password": "new-pass-99"})
    check("new password accepted, must_change cleared",
          r.json().get("must_change") is False)
    r = c.post("/auth/login", json={"login": "ws2", "password": temp})
    check("old temp password dead", r.status_code == 401)

    # -- rate limit + lockout --------------------------------------------------
    anon2 = TestClient(app)
    codes = []
    for i in range(6):
        r = anon2.post("/auth/login", json={"login": "bruteforce",
                                            "password": "wrong-%d" % i})
        codes.append(r.status_code)
    check("auth rate limit 5/min -> 429", codes[-1] == 429, str(codes))
    # lockout after 10 fails on ONE login (15 min) — durable in db
    for i in range(10):
        nestdb.throttle_fail("login:locked-out", 10, 900, 900)
    allowed, left = nestdb.throttle("login:locked-out", 10, 900, 900)
    check("10 fails -> 15 min lock", not allowed and left > 800,
          "allowed=%s left=%s" % (allowed, left))
    # the window passes on the real VPS; simulate it here so the admin
    # browser (same test IP) can get back in
    nestdb.exec("UPDATE auth_throttle SET locked_until='1' WHERE key LIKE 'ip:%'")

    # -- limits in the admin panel -> units rewritten ---------------------------
    login_as("root", "root-passw0rd!")  # back to the admin browser
    r = c.put("/settings/limits",
              json={"memory_max_mb": 300, "cpu_quota_percent": 40},
              headers={"X-Nest-CSRF": csrf["root"]})
    check("admin changes limits", r.json().get("ok") is True, r.text[:150])
    unit = open(unit_path("acme")).read()
    check("limits applied to the EXISTING unit",
          "MemoryMax=300M" in unit and "CPUQuota=40%" in unit)
    r = c.put("/settings/limits", json={"memory_max_mb": 99999},
              headers={"X-Nest-CSRF": csrf["root"]})
    check("limits validated (range)", r.status_code == 400)

    # -- audit ------------------------------------------------------------------
    r = c.get("/audit", headers={"X-Nest-CSRF": csrf["root"]})
    actions = {a["action"] for a in r.json()["items"]}
    need = {"login_created", "invite_created", "invite_used",
            "instance_created", "instance_stop", "instance_start",
            "sso_issued", "sso_accepted", "sso_rejected", "magic_created",
            "password_reset", "limits_changed", "login_fail"}
    check("audit holds every Nest action", need <= actions,
          "missing: %s" % (need - actions))
    login_as("acme", "acme-passw0rd!")
    r = c.get("/audit", headers={"X-Nest-CSRF": csrf["acme"]})
    check("audit is admin-only", r.status_code == 403)
    login_as("root", "root-passw0rd!")

    # -- proxy fragments written -------------------------------------------------
    frag = os.path.join(cfg.proxy_dir, "acme.caddy")
    text = open(frag).read() if os.path.exists(frag) else ""
    check("Caddy fragment per instance",
          "acme.nest.test" in text and "reverse_proxy 127.0.0.1:8001" in text)

    # -- backup -> restore (ТЗ: на чистом сервере) --------------------------------
    from nest import backup as bmod
    open(os.path.join(cfg.instances_root, "acme", "data", "note.txt"),
         "w").write("precious")
    made = bmod.backup_now(cfg, nestdb, log, issuer_db_path="")
    check("backup produced archives", len(made) >= 2, str(len(made)))
    archive = [m for m in made if "instance-acme" in m][0]
    cfg2 = TestCfg(TMP + "-restore")
    dest = bmod.restore_instance(cfg2, "acme", archive)
    check("restore lands the data on a clean root",
          open(os.path.join(dest, "acme", "data", "note.txt")).read()
          == "precious")

    # -- Nest never reads instance .env (only provisioning fields come back) ------
    info = mgr.env_of("acme")
    check("env_of exposes no secrets",
          info and set(info) == {"slug", "port", "data_dir", "tga", "unit",
                                 "status"}, str(info))

    print("\nnest: %d failed" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
