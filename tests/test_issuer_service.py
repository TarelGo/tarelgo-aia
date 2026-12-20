"""Standalone suite for the Temple Issuer (no network, in-process ASGI).

Covers the ТЗ test list: issue -> valid NULL1; idempotent re-issue;
validate catches a typo; lookup/resolve work; key auth; audit trail.
Run: python3 tests/test_issuer_service.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "temple-issuer"))

from fastapi.testclient import TestClient  # noqa: E402

from issuer.main import create_app  # noqa: E402
from issuer import null1  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print(("  OK  " if cond else " FAIL ") + name + ((" — " + detail) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def hdr():
    return {"Authorization": "Bearer test-key-0123456789abcdef"}


def main():
    tmp = tempfile.mkdtemp(prefix="issuer-test-")
    app = create_app(os.path.join(tmp, "issuer.db"), api_key="test-key-0123456789abcdef")
    c = TestClient(app)

    # -- issue -> well-formed NULL1 ------------------------------------
    r = c.post("/issue", headers=hdr(), json={
        "issuer": "nest", "class": "PLUGIN", "workspace": "acme"})
    check("issue 200", r.status_code == 200, r.text[:200])
    sigil = r.json().get("sigil", "")
    ok, reason, serial = null1.validate(sigil)
    check("issued NULL1 is well-formed", ok, reason)
    check("sigil shape NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C",
          sigil.count("-") == 6 and len(sigil) == 37, sigil)

    # -- idempotency ----------------------------------------------------
    r2 = c.post("/issue", headers=hdr(), json={
        "issuer": "nest", "class": "PLUGIN", "workspace": "acme"})
    check("re-issue returns the SAME sigil", r2.json().get("sigil") == sigil)
    check("re-issue flags created=false", r2.json().get("created") is False)

    # idempotency is scoped by (issuer, workspace, agent_id)
    r3 = c.post("/issue", headers=hdr(), json={
        "issuer": "nest", "class": "PLUGIN", "workspace": "other"})
    check("different workspace -> different sigil",
          r3.json().get("sigil") not in ("", sigil))

    # agent-level idempotency (temple instances path)
    ra = c.post("/issue", headers=hdr(), json={
        "issuer": "temple:acme", "class": "PRM", "agent_id": "agent-1",
        "workspace": "acme", "tga": "tga_abcd2345"})
    rb = c.post("/issue", headers=hdr(), json={
        "issuer": "temple:acme", "class": "PRM", "agent_id": "agent-1",
        "workspace": "acme", "tga": "tga_abcd2345"})
    check("agent issue idempotent",
          ra.json().get("sigil") == rb.json().get("sigil") != "")
    agent_sigil = ra.json().get("sigil")

    # -- validation catches a typo --------------------------------------
    bad = sigil[:-1] + ("W" if sigil[-1] != "W" else "X")
    rv = c.post("/validate", headers=hdr(), json={"sigil": bad})
    j = rv.json()
    check("validate catches a tampered check char", j.get("valid") is False,
          str(j))
    rv = c.post("/validate", headers=hdr(), json={"sigil": sigil})
    check("validate accepts the real sigil", rv.json().get("valid") is True)
    rv = c.post("/validate", headers=hdr(),
                json={"sigil": "NULL1-00000-00000-00000-00000-000000"})
    check("validate rejects wrong shape", rv.json().get("valid") is False)

    # -- resolve / lookup ------------------------------------------------
    rr = c.post("/resolve", headers=hdr(),
                json={"agent_id": "agent-1", "workspace": "acme"})
    check("resolve finds the agent sigil",
          rr.json().get("sigil") == agent_sigil, rr.text[:200])
    rl = c.post("/lookup", headers=hdr(), json={"sigil": agent_sigil})
    lj = rl.json()
    check("lookup returns the full card",
          lj.get("class") == "PRM" and lj.get("tga") == "tga_abcd2345"
          and lj.get("issuer") == "temple:acme", str(lj))
    fresh_serial = null1.new_serial()
    unknown = null1.format_sigil(fresh_serial, null1.check_value(fresh_serial))
    rl404 = c.post("/lookup", headers=hdr(), json={"sigil": unknown})
    check("lookup of unknown (well-formed) sigil -> 404", rl404.status_code == 404)

    # -- auth ------------------------------------------------------------
    r401 = c.post("/issue", json={"issuer": "nest", "class": "PLUGIN"})
    check("no key -> 401", r401.status_code == 401)
    r401b = c.post("/issue", headers={"Authorization": "Bearer wrong"},
                   json={"issuer": "nest", "class": "PLUGIN"})
    check("wrong key -> 401", r401b.status_code == 401)
    rh = c.get("/health")
    check("health is public", rh.status_code == 200 and rh.json().get("ok"))

    # -- classes & validation of input -----------------------------------
    rbad = c.post("/issue", headers=hdr(),
                  json={"issuer": "nest", "class": "BOGUS"})
    check("unknown class rejected", rbad.status_code == 400)
    rnoiss = c.post("/issue", headers=hdr(), json={"class": "PLUGIN"})
    check("missing issuer rejected", rnoiss.status_code == 400)

    # -- stats & audit ----------------------------------------------------
    rs = c.get("/stats", headers=hdr())
    st = rs.json()
    check("stats total >= 3", st.get("total", 0) >= 3, str(st))
    check("stats by_class has PLUGIN", "PLUGIN" in st.get("by_class", {}))
    rau = c.get("/audit", headers=hdr(), params={"limit": 50})
    acts = {i["action"] for i in rau.json().get("items", [])}
    check("audit holds issued/resolved/lookup",
          {"sigil_issued", "sigil_resolved", "sigil_lookup"} <= acts, str(acts))
    rau2 = c.get("/audit")
    check("audit needs the key", rau2.status_code == 401)

    print("\n%s: %d checks, %d failed" %
          ("issuer", len(FAILS) + (10 if False else 0) + 22 - len(FAILS), len(FAILS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
