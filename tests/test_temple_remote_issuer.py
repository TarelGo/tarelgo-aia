"""Standalone temple 3.2 remote-issuer suite — the plugin's issuance in
issuer_mode=remote routes through ctx.http into the REAL Temple Issuer
app (in-process ASGI). The local sigils table becomes a cache: the
registry is the single source of truth.

Run: python3 tests/test_temple_remote_issuer.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "temple-issuer"))

os.environ["TEMPLE_ISSUER_KEY"] = "issuer-key-0123456789abcdef"
os.environ["NEST_INSTANCE_SLUG"] = "acme"
os.environ["TARELGO_OWNER_NULL1"] = ""

from fastapi.testclient import TestClient  # noqa: E402

from issuer.main import create_app as issuer_app_factory  # noqa: E402
from plugins.temple.tests.temple_fixtures import make_temple  # noqa: E402

FAILS = []
ISSUER_KEY = "issuer-key-0123456789abcdef"


def check(name, cond, detail=""):
    print(("  OK  " if cond else " FAIL ") + name +
          ((" — " + str(detail)[:200]) if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def route_http_into_issuer(issuer_client, base="http://127.0.0.1:9100"):
    """ctx.http -> TestClient(issuer_app) for issuer URLs; deny the rest."""
    def http(method, url, headers=None, body=None, timeout=8):
        if not url.startswith(base):
            return {"ok": False, "status": 0, "text": "",
                    "error": "host not in permissions.network"}
        path = url[len(base):]
        r = issuer_client.request(method, path, headers=headers or {},
                                  content=body.encode()
                                  if isinstance(body, str) else body)
        return {"ok": r.status_code < 400, "status": r.status_code,
                "text": r.text, "error": ""}
    return http


import json


def sigil_from_detail(det):
    """Action details carry the sigil as JSON or as a bare token."""
    try:
        j = json.loads(det)
        if isinstance(j, dict) and j.get("sigil"):
            return str(j["sigil"])
    except (ValueError, TypeError):
        pass
    for tok in str(det).replace('"', " ").split():
        if tok.startswith("NULL1-") and len(tok) == 37:
            return tok
    return ""


def main():
    issuer_app = issuer_app_factory(
        os.path.join(tempfile.mkdtemp(prefix="temple-remote-"),
                     "issuer.db"), api_key=ISSUER_KEY)
    ic = TestClient(issuer_app)

    tmp = tempfile.mkdtemp(prefix="temple-remote-tmp-")
    mod, ctx, _disc = make_temple(tmp, cfg={
        "sigils": "true",
        "issuer_mode": "remote",
        "issuer_url": "http://127.0.0.1:9100",
    })
    ctx.http = route_http_into_issuer(ic)
    mod.CTX = ctx

    # -- issue goes THROUGH the registry ------------------------------------
    ok, det = mod.action_temple_sigil_issue({"agent_id": "agent-1",
                                             "class": "PRM"}, {})
    check("remote issue ok", ok, det)
    from issuer import null1 as n1mod
    sigil = sigil_from_detail(det)
    ok2, reason, _s = n1mod.validate(sigil)
    check("issued NULL1 is registry-made and well-formed", ok2, reason)
    stats = ic.get("/stats",
                   headers={"Authorization": "Bearer " + ISSUER_KEY}).json()
    check("registry recorded the agent sigil with workspace",
          any("acme" in str(v) for v in
              [stats.get("by_workspace", {})]), str(stats))

    # -- idempotency: second issue returns the SAME NULL1 --------------------
    ok3, det3 = mod.action_temple_sigil_issue({"agent_id": "agent-1"}, {})
    check("re-issue idempotent (same sigil)",
          sigil_from_detail(det3) == sigil, det3)
    again = mod._sigil_issue("agent-1")
    check("same sigil twice", again[0] == sigil, str(again[:1]))

    # -- local row is a CACHE: wipe it, the registry restores it --------------
    mod._q("DELETE FROM sigils WHERE agent_id='agent-1'")
    card = mod._sigil_lookup(sigil)
    check("cache miss -> registry lookup restores the card",
          bool(card) and card["sigil"] == sigil, str(card)[:100])
    again2 = mod._sigil_issue("agent-1")
    check("after cache wipe, issue still returns the SAME registry sigil",
          again2[0] == sigil, str(again2[:1]))

    # -- issuer DOWN -> loud fail-closed, never a local fallback --------------
    ctx.http = lambda *a, **k: {"ok": False, "status": 0, "text": "",
                                "error": "connection refused"}
    okd, detd = mod.action_temple_sigil_issue({"agent_id": "agent-9"}, {})
    check("issuer down -> issuance fails closed",
          okd is False and "issuer" in detd.lower(), detd)
    okd2, detd2 = mod.action_temple_sigil_resolve({"agent_id": "agent-1"}, {})
    # resolve for a cached agent still works offline (cache!) — the ТЗ says
    # the local table IS the cache, so cached resolve is by design
    check("cached resolve still answers while the issuer is down",
          okd2, detd2)
    okd3, detd3 = mod.action_temple_sigil_issue({"agent_id": "brand-new"}, {})
    check("brand-new agent NOT invented locally", okd3 is False, detd3)

    # -- ping shows the issuer mode -------------------------------------------
    okp, detp = mod.action_temple_ping({}, {})
    check("ping reports issuer_mode=remote", "remote" in str(detp), detp)

    # -- local mode unaffected (regression) ------------------------------------
    tmp2 = tempfile.mkdtemp(prefix="temple-local-tmp-")
    mod2, ctx2, _ = make_temple(tmp2, cfg={"sigils": "true"})
    okl, detl = mod2.action_temple_sigil_issue({"agent_id": "loc"}, {})
    check("local mode still issues locally", okl, detl)

    print("\ntemple-remote: %d failed" % len(FAILS))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
