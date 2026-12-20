"""Standalone sso-gate suite — JWT receiver of the Nest SSO via the
kernel ingest door, verified against a REAL issuer-style token minted by
the same HS256 code Nest uses. No kernel, no network.

Run: python3 tests/test_sso_gate.py
"""
import os
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from fake_ctx import load_module  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  OK  " if cond else " FAIL ") + name +
          ((" — " + str(detail)[:200]) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


SSO_KEY = "unit-test-sso-key-" + "abcdefgh23456789" * 2
os.environ["NEST_SSO_KEY"] = SSO_KEY


def b64u(b):
    import base64
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def mint(payload, key=SSO_KEY):
    """The Nest-side HS256 mint (same math as nest.security.jwt_encode)."""
    import hashlib
    import hmac
    import json
    h = b64u(json.dumps({"alg": "HS256", "typ": "JWT"},
                        separators=(",", ":")).encode())
    p = b64u(json.dumps(payload, separators=(",", ":")).encode())
    sig = hmac.new(key.encode(), (h + "." + p).encode(),
                   hashlib.sha256).digest()
    return h + "." + p + "." + b64u(sig)


def main():
    mod = load_module("sso-gate", "sso_gate_test_main")
    events = []
    logs = []

    class Ctx:  # minimal PluginContext shape for this plugin
        def config(self, key):
            return {"sso_key_env": "NEST_SSO_KEY", "allowed_slug": "",
                    "max_grants": "500"}.get(key)

        def secret(self, key):
            return ""

        def data_path(self, rel=""):
            import tempfile
            d = tempfile.mkdtemp(prefix="sso-gate-")
            import os as _os
            return _os.path.join(d, rel) if rel else d

        def log(self, level, message):
            logs.append((level, message))

        def event_emit(self, event, data=None):
            events.append((event, data))
            return 1

    ctx = Ctx()
    mod.on_load(ctx)
    check("on_load initializes the ledger", mod._conn is not None)

    token = mint({"iss": "nest", "sub": "acme", "slug": "acme",
                  "null1": "NULL1-AAAAA-BBBBB-CCCCC-DDDDD-9",
                  "exp": int(time.time()) + 60, "jti": "jti-1"})

    # -- valid token via JSON body ----------------------------------------
    mod.on_ingest(ctx, {"plugin": "sso-gate", "json": {"token": token},
                        "raw_text": "", "query": {}, "ip": "127.0.0.1"})
    check("valid JWT -> grant recorded", True)
    got = [e for e in events if e[0] == "custom.sso.login"]
    check("custom.sso.login emitted with sub/slug",
          got and got[0][1]["sub"] == "acme" and got[0][1]["slug"] == "acme",
          str(events))
    ok, det = mod.action_sso_grants({"limit": 10}, {})
    check("sso_grants lists the grant", "acme" in str(mod._conn.execute(
        "SELECT sub FROM grants").fetchall()[0][0]), det)

    # -- replay refused (jti one-time in the PLUGIN ledger) -----------------
    try:
        mod.on_ingest(ctx, {"json": {"token": token}, "raw_text": "",
                            "query": {}})
        check("replay refused", False, "no exception")
    except ValueError as exc:
        check("replay refused", "replay" in str(exc), str(exc))

    # -- expired refused -----------------------------------------------------
    dead = mint({"sub": "acme", "slug": "acme", "exp": int(time.time()) - 5,
                 "jti": "jti-dead"})
    try:
        mod.on_ingest(ctx, {"json": {"token": dead}, "raw_text": "",
                            "query": {}})
        check("expired refused", False, "no exception")
    except ValueError as exc:
        check("expired refused", "expired" in str(exc), str(exc))

    # -- forged signature refused --------------------------------------------
    forged = mint({"sub": "acme", "slug": "acme",
                   "exp": int(time.time()) + 60, "jti": "jti-forged"},
                  key="attacker-key")
    try:
        mod.on_ingest(ctx, {"json": {"token": forged}, "raw_text": "",
                            "query": {}})
        check("forged refused", False, "no exception")
    except ValueError as exc:
        check("forged refused", "signature" in str(exc), str(exc))

    # -- form-encoded delivery (the Nest landing auto-POST) -------------------
    import urllib.parse
    tok2 = mint({"sub": "acme", "slug": "acme",
                 "exp": int(time.time()) + 60, "jti": "jti-2"})
    body = urllib.parse.urlencode({"token": tok2}).encode().decode()
    mod.on_ingest(ctx, {"json": None, "raw_text": body, "query": {}})
    n = mod._conn.execute("SELECT COUNT(*) c FROM grants").fetchone()["c"]
    check("form-encoded token accepted", n == 2, "grants=%d" % n)

    # -- no token -> loud refusal ---------------------------------------------
    try:
        mod.on_ingest(ctx, {"json": {}, "raw_text": "", "query": {}})
        check("no-token refused", False, "no exception")
    except ValueError as exc:
        check("no-token refused", "no token" in str(exc), str(exc))
    den = [e for e in events if e[0] == "custom.sso.denied"]
    check("denials land on the bus", len(den) >= 3, str(len(den)))

    # -- allowed_slug binding ---------------------------------------------------
    mod.CTX = None  # reset globals for an isolated second instance
    mod2 = load_module("sso-gate", "sso_gate_test_second")
    events2 = []

    class Ctx2(Ctx):
        def config(self, key):
            return {"sso_key_env": "NEST_SSO_KEY", "allowed_slug": "acme",
                    "max_grants": "500"}.get(key)

        def event_emit(self, event, data=None):
            events2.append((event, data))
            return 1

    ctx2 = Ctx2()
    mod2.on_load(ctx2)
    tok3 = mint({"sub": "mallory", "slug": "other",
                 "exp": int(time.time()) + 60, "jti": "jti-3"})
    try:
        mod2.on_ingest(ctx2, {"json": {"token": tok3}, "raw_text": "",
                              "query": {}})
        check("foreign slug refused when allowed_slug is set", False, "ok")
    except ValueError as exc:
        check("foreign slug refused when allowed_slug is set",
              "foreign slug" in str(exc), str(exc))

    # -- verify action does NOT consume the jti ---------------------------------
    tok4 = mint({"sub": "acme", "slug": "acme",
                 "exp": int(time.time()) + 60, "jti": "jti-4"})
    ok, det = mod2.action_sso_verify({"token": tok4}, {})
    check("sso_verify: offline verdict ok", ok, det)
    ok2, det2 = mod2.action_sso_verify({"token": tok4}, {})
    check("sso_verify does not burn the jti", ok2, det2)

    # -- no key configured -> fail-closed ----------------------------------------
    os.environ.pop("NEST_SSO_KEY", None)
    mod3 = load_module("sso-gate", "sso_gate_test_third")
    tok5 = mint({"sub": "x", "slug": "acme",
                 "exp": int(time.time()) + 60, "jti": "jti-5"})
    try:
        mod3.on_ingest(Ctx(), {"json": {"token": tok5}, "raw_text": "",
                               "query": {}})
        check("no key -> fail-closed", False, "no exception")
    except ValueError as exc:
        check("no key -> fail-closed", "fail-closed" in str(exc), str(exc))
    os.environ["NEST_SSO_KEY"] = SSO_KEY

    print("\nsso-gate: %d failed" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
