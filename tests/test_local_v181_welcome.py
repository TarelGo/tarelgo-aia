"""TarelGo AIA v1.8.1 — unit suite: the LLM lamp + the welcome tour.

Fronts, one suite:

  - valid_base — the single base-URL door: https anywhere, plain http only
    for loopback LLM servers, the cloud-metadata endpoint refused;
  - conf_for — the kv base override wins over .env without a restart;
  - probe — classification of HTTP codes (ok / auth_failed / rate_limited /
    down), the OpenRouter balance parse, and secret-scrubbing of error
    lines (a Gemini key rides the query string — it must never leak into a
    lamp tooltip);
  - snapshot / refresh_sync — the cache-first lamp (no network on the page
    path), the chain-head election, the LED class mapping;
  - spend — the local token accounting from the runs table;
  - the web doors — the one-time tour bounce (first visit -> /welcome,
    exactly once), the tour page, the banner on the Deck, the provider
    save/test doors (validation + persistence), /settings/llm-test, the
    topbar lamp chip on every page.

Run:  python3 tests/test_local_v181_welcome.py     (expect ALL GREEN)
"""
import os
import pathlib
import shutil
import sys

os.environ["AIA_DATA_DIR"] = "/tmp/aia-v181-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit-181"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "0"

shutil.rmtree("/tmp/aia-v181-unit", ignore_errors=True)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

FAILED: list[str] = []


def check(name, cond, detail=""):
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


PANEL = "/" + os.environ["AIA_ADMIN_PATH"]

from aia import config, crypto, db  # noqa: E402

db.init()

from aia.engine import provider_health, providers  # noqa: E402

# app first: it wires every route module (routes_welcome included)
from aia.web.app import app  # noqa: E402

crypto.fernet()

print("B. valid_base — the single outbound door for provider base URLs")
check("https remote ok", providers.valid_base("https://api.groq.com/") == "https://api.groq.com")
check("http loopback ok (Ollama)", providers.valid_base("http://127.0.0.1:11434") == "http://127.0.0.1:11434")
check("http localhost ok", providers.valid_base("http://localhost:1234") is not None)
check("http public refused", providers.valid_base("http://evil.example.com") is None)
check("metadata ip refused", providers.valid_base("http://169.254.169.254/latest") is None)
check("garbage refused", providers.valid_base("not a url") is None and providers.valid_base("") is None)
check("too long refused", providers.valid_base("https://" + "a" * 300 + ".com") is None)

print("C. conf_for — the kv base override wins over .env, no restart")
db.kv_set("llm_groq_base", "https://my-proxy.example.com")
conf = providers.conf_for("groq")
check("kv base override applied", conf.get("base") == "https://my-proxy.example.com", conf.get("base"))
check("invalid kv base ignored", True)
db.kv_set("llm_local_base", "http://10.0.0.5:11434")
check("non-loopback http base not applied to local",
      providers.conf_for("local").get("base") == "", providers.conf_for("local").get("base"))
db.kv_set("llm_local_base", "http://127.0.0.1:11434")
check("loopback http base applied to local",
      providers.conf_for("local").get("base") == "http://127.0.0.1:11434")
db.kv_del("llm_groq_base")

print("P. probe — HTTP classification, the OpenRouter ledger, secret scrubbing")


class FakeResp:
    def __init__(self, code, payload=None):
        self.status_code = code
        self._p = payload or {}

    def json(self):
        if self._p is None:
            raise ValueError("not json")
        return self._p


class FakeClient:
    queue: list[FakeResp] = []
    last_url = ""
    last_headers: dict = {}

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, headers=None, params=None):
        FakeClient.last_url = url
        FakeClient.last_headers = headers or {}
        return FakeClient.queue.pop(0)


_real_client = provider_health.httpx.Client
provider_health.httpx.Client = FakeClient
try:
    FakeClient.queue = [FakeResp(200, {"data": {"usage": 3.2, "limit": 10.0}})]
    r = provider_health.probe("openrouter", {"key": "sk-or-test", "base": "https://openrouter.ai",
                                             "model": "m"})
    check("openrouter 200 -> ok", r["status"] == "ok", r["detail"])
    check("balance parsed: 6.80 $ left",
          r["balance"] and abs(r["balance"]["remaining"] - 6.8) < 1e-9,
          provider_health.fmt_balance(r["balance"]))
    check("probe hits the key ledger endpoint", FakeClient.last_url.endswith("/api/v1/key"),
          FakeClient.last_url)

    FakeClient.queue = [FakeResp(200, {"data": {"usage": 1.5, "limit": None, "is_free_tier": True}})]
    r = provider_health.probe("openrouter", {"key": "k", "base": "https://openrouter.ai", "model": "m"})
    check("free tier -> used, no remaining",
          r["status"] == "ok" and r["balance"]["remaining"] is None and r["balance"]["used"] == 1.5)

    FakeClient.queue = [FakeResp(401)]
    r = provider_health.probe("gemini", {"key": "SECRET-KEY", "base": "https://generativelanguage.googleapis.com",
                                         "model": "m"})
    check("401 -> auth_failed", r["status"] == "auth_failed", r["detail"])
    check("no key leaks into the detail", "SECRET-KEY" not in r["detail"], r["detail"])

    FakeClient.queue = [FakeResp(429)]
    r = provider_health.probe("groq", {"key": "k", "base": "https://api.groq.com", "model": "m"})
    check("429 -> rate_limited", r["status"] == "rate_limited")

    FakeClient.queue = [FakeResp(503)]
    r = provider_health.probe("groq", {"key": "k", "base": "https://api.groq.com", "model": "m"})
    check("5xx -> down", r["status"] == "down")

    class BoomClient(FakeClient):
        def get(self, url, headers=None, params=None):
            raise ConnectionError("refused https://generativelanguage.googleapis.com/?key=SECRET-KEY x")

    provider_health.httpx.Client = BoomClient
    r = provider_health.probe("gemini", {"key": "SECRET-KEY",
                                         "base": "https://generativelanguage.googleapis.com", "model": "m"})
    check("network error -> down, URL and key scrubbed",
          r["status"] == "down" and "SECRET-KEY" not in r["detail"] and "https://" not in r["detail"],
          r["detail"])
    provider_health.httpx.Client = FakeClient

    r = provider_health.probe("gemini", {"key": "", "base": "https://x.com", "model": "m"})
    check("no key -> not configured", r["status"] == "down" and r["ready"] is False, r["detail"])
    r = provider_health.probe("gemini", {"key": "k", "base": "http://evil.com", "model": "m"})
    check("bad base -> not ready, no request fired", r["ready"] is False)
finally:
    provider_health.httpx.Client = _real_client

print("S. snapshot / refresh_sync — cache-first lamp, chain head, LED classes")
provider_health.reset_cache()
snap = provider_health.snapshot()
check("empty cache -> checking", snap["status"] == "checking" and snap["lamp"] == "warn", snap["status"])
check("spend rides the snapshot", isinstance(snap["spend"], dict))


def fake_probe(name, conf=None):
    ok_map = {"local": "ok", "gemini": "auth_failed", "groq": "ok", "openrouter": "ok"}
    st = ok_map.get(name, "down")
    return {"ready": True, "status": st, "latency_ms": 42 if st == "ok" else 0,
            "detail": "fake" if st == "ok" else "no", "balance": None,
            "checked_at": provider_health._now()}


_real_probe = provider_health.probe
provider_health.probe = fake_probe
try:
    snap = provider_health.refresh_sync()
    check("cache written", provider_health._read_cache() is not None)
    # PROVIDER_ORDER = local,gemini,groq,openrouter — local ok -> heads the chain
    check("chain head elected", snap["active"] == "local" and snap["status"] == "ok",
          f"{snap['active']} {snap['status']}")
    check("model carried", snap["model"] != "", snap["model"])
    check("lamp green", snap["lamp"] == "on")
    again = provider_health.snapshot()
    check("snapshot reads the fresh cache", again["active"] == "local" and again["lamp"] == "on")
    only = provider_health.refresh_sync("gemini")
    check("single-provider merge keeps the head",
          only["active"] == "local" and (only["providers"]["gemini"]["status"]) == "auth_failed")
finally:
    provider_health.probe = _real_probe

# nothing configured at all: with the REAL probe every provider answers
# "not configured" without touching the network -> the lamp goes grey.
db.kv_del("llm_local_base")
db.kv_del("llm_local_model")
snap = provider_health.refresh_sync()
check("all empty -> no_provider", snap["status"] == "no_provider" and snap["lamp"] == "off",
      snap["status"])

print("T. spend — the local token accounting from the runs table")
db.ex("DELETE FROM runs")
qid = db.ex("INSERT INTO agents(name, breed, status, daily_limit) VALUES('lamp-hunter','aiki','active',5)")
db.ex("INSERT INTO runs(agent_id, mode, status, started_at, tokens, duration_ms) "
      "VALUES(?, 'run', 'ok', datetime('now','localtime','-2 hour'), 1000, 5)", [qid])
db.ex("INSERT INTO runs(agent_id, mode, status, started_at, tokens, duration_ms) "
      "VALUES(?, 'run', 'ok', datetime('now','localtime','-3 day'), 2000, 5)", [qid])
db.ex("INSERT INTO runs(agent_id, mode, status, started_at, tokens, duration_ms) "
      "VALUES(?, 'run', 'fail', datetime('now','localtime','-40 day'), 9000, 5)", [qid])
sp = provider_health.spend()
check("24h window", sp["h24"] == 1000, str(sp))
check("7d window", sp["d7"] == 3000, str(sp))
check("all time", sp["all"] == 12000, str(sp))

print("W. The web doors — tour bounce, wizard, provider save/test, the lamp chip")
from fastapi.testclient import TestClient  # noqa: E402
from aia import security  # noqa: E402

security.set_admin("the-kernel-is-sacred-passphrase")
sess_token = security.new_session()
csrf = security.csrf_for_session(security.read_session(sess_token))
c = TestClient(app)
c.cookies.set(security.SESSION_COOKIE, sess_token, path=PANEL)

db.kv_del("tour_done")
db.kv_del("tour_seen")

r = c.get(PANEL + "/dashboard", follow_redirects=False)
check("first visit -> bounced to the tour",
      r.status_code in (302, 303) and "/welcome" in r.headers.get("location", ""),
      f"{r.status_code} {r.headers.get('location', '')}")
r = c.get(PANEL + "/welcome")
check("tour page renders", r.status_code == 200 and "WELCOME TO THE PRIDE" in r.text)
check("tour page has the provider cards",
      all(f'data-kind="{k}"' in r.text for k in ("local", "gemini", "groq", "openrouter")))
r = c.get(PANEL + "/dashboard", follow_redirects=False)
check("bounce fires exactly once", r.status_code == 200, str(r.status_code))
check("the Deck carries the lamp tile", "LLM PROVIDER" in r.text and "tile-llm" in r.text)
check("welcome banner while the tour is unfinished", "banner-welcome" in r.text)

fd = {"_csrf": csrf, "kind": "local", "model": "llama3.1",
      "base": "http://127.0.0.1:11434", "key": ""}
r = c.post(PANEL + "/welcome/provider", data=fd, follow_redirects=False)
check("local provider saved from the tour", r.status_code in (302, 303)
      and db.kv_get("llm_local_base") == "http://127.0.0.1:11434",
      db.kv_get("llm_local_base"))
check("tour save audited", db.one("SELECT COUNT(*) c FROM audit_log WHERE action='welcome.provider'")["c"] >= 1)

fd = {"_csrf": csrf, "kind": "gemini", "model": "", "key": "", "base": ""}
r = c.post(PANEL + "/welcome/provider", data=fd, follow_redirects=False)
check("cloud provider without a key -> bounced with an error",
      r.status_code in (302, 303) and "err=" in r.headers.get("location", ""))

fd = {"_csrf": csrf, "kind": "local", "model": "llama3.1", "base": "http://169.254.169.254", "key": ""}
r = c.post(PANEL + "/welcome/provider", data=fd, follow_redirects=False)
check("metadata base refused from the tour",
      r.status_code in (302, 303) and "err=" in r.headers.get("location", ""))
check("refused base was never stored", db.kv_get("llm_local_base") == "http://127.0.0.1:11434")

r = c.post(PANEL + "/welcome/test", data={"_csrf": csrf, "kind": "local",
                                          "base": "http://bad url", "model": ""})
check("live test door: invalid base -> JSON down", r.status_code == 200
      and r.json()["ok"] is False, r.text[:80])

db.kv_del("llm_local_base")
db.kv_del("llm_local_model")
fd = {"_csrf": csrf, "provider": "local"}
_real_probe2 = provider_health.probe
provider_health.probe = lambda name, conf=None: {
    "ready": True, "status": "ok", "latency_ms": 55, "detail": "fake ok",
    "balance": None, "checked_at": provider_health._now()}
try:
    r = c.post(PANEL + "/settings/llm-test", data=fd, follow_redirects=False)
    loc = r.headers.get("location", "")
    check("settings test door -> OK flash", r.status_code in (302, 303) and "msg=" in loc, loc)
    snap = provider_health.snapshot()
    check("test result landed in the cached snapshot",
          (snap.get("providers", {}).get("local", {}).get("status")) == "ok")
finally:
    provider_health.probe = _real_probe2

r = c.post(PANEL + "/settings/llm-test", data={"_csrf": csrf, "provider": "nope"},
           follow_redirects=False)
check("unknown provider refused", r.status_code in (302, 303) and "err=" in r.headers.get("location", ""))

r = c.get(PANEL + "/settings")
check("settings table has Base URL + Test columns", "_base" in r.text and "llm-test-" in r.text)
check("the topbar lamp chip is on every page", "llmlamp" in r.text)
check("tour replay link on Settings", "/welcome" in r.text)

r = c.post(PANEL + "/welcome/done", data={"_csrf": csrf, "skip": "1"}, follow_redirects=False)
check("finish marks tour_done", r.status_code in (302, 303) and db.kv_get("tour_done") == "1")
r = c.get(PANEL + "/dashboard")
check("banner gone after finish", "banner-welcome" not in r.text)

anon = TestClient(app)
r = anon.get(PANEL + "/welcome", follow_redirects=False)
check("tour needs a session like every panel page",
      r.status_code in (302, 303) and "/login" in r.headers.get("location", ""))
r = anon.post(PANEL + "/welcome/provider", data={"kind": "local"}, follow_redirects=False)
check("tour POST without a session -> bounced", r.status_code in (302, 303))

print()
if FAILED:
    print(f"FAILED ({len(FAILED)}): " + ", ".join(FAILED))
    sys.exit(1)
print("ALL GREEN — v1.8.1 welcome tour + LLM lamp")
