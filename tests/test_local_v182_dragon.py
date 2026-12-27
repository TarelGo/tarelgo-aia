"""TarelGo AIA v1.8.2 — unit suite: dragon-lamp (the CN tier + tokens left).

Fronts, one suite:

  - the catalog (aia/web/provider_catalog.py): every chain member has a
    card, every card has a config entry, the CN tier renders first, the
    one-source-of-truth check() reports nothing;
  - the chain dispatch (aia/engine/providers.py): every OpenAI-flavored
    member has a CHAT_SUFFIX path;
  - probe routing (aia/engine/provider_health.py): the DeepSeek models +
    /user/balance ledger parse, the zai/custom models-then-chat-ping
    fallback, the 401 classification, the keyless custom gateway;
  - the monthly token budget: kv round-trip, left = limit - 30d spend;
  - the web doors: the tour renders the grouped catalog (CN group first,
    DeepSeek card with the ledger tooltip, one-click local presets), the
    deepseek/zai/custom save+test doors (key required, base required for
    custom, keyless custom accepted), the settings table (region badges,
    key-desk links, the budget row) and the budget save.

Run:  python3 tests/test_local_v182_dragon.py     (expect ALL GREEN)
"""
import os
import pathlib
import shutil
import sys

os.environ["AIA_DATA_DIR"] = "/tmp/aia-v182-unit"
os.environ["AIA_ADMIN_PATH"] = "panel-unit-182"
os.environ["AIA_SCHEDULER"] = "0"
os.environ["AIA_DEMO_SEED"] = "0"
os.environ["AIA_PLUGINS"] = "0"

shutil.rmtree("/tmp/aia-v182-unit", ignore_errors=True)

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
from aia.web import provider_catalog  # noqa: E402

# app first: it wires every route module (routes_welcome included)
from aia.web.app import app  # noqa: E402

crypto.fernet()

print("A. the catalog — one source of truth for the tour and Settings")
problems = provider_catalog.check()
check("catalog consistent", problems == [], "; ".join(problems))
check("every chain member has a card",
      all(n in provider_catalog.CATALOG for n in provider_health.NAMES),
      str(provider_health.NAMES))
check("every card has a config entry",
      all(k in config.PROVIDERS for k in provider_catalog.CATALOG))
check("catalog order is CN first",
      [r["region"] for r in provider_catalog.ordered()][:4] == ["cn"] * 4,
      str([r["name"] for r in provider_catalog.ordered()][:4]))
check("deepseek + zai head the CN group",
      [r["name"] for r in provider_catalog.ordered()][:2] == ["deepseek", "zai"])
check("local presets carry the four stock ports",
      {p["base"] for p in provider_catalog.CATALOG["local"]["presets"]} ==
      {"http://127.0.0.1:11434", "http://127.0.0.1:1234",
       "http://127.0.0.1:8080", "http://127.0.0.1:8000"})
check("every cloud card carries a key desk URL",
      all(provider_catalog.CATALOG[k]["key_url"]
          for k in ("deepseek", "zai", "qwen", "moonshot", "openai",
                    "gemini", "groq", "openrouter")))

print("B. the chain dispatch — one suffix map for every OpenAI flavor")
check("default order starts with the CN tier",
      config.PROVIDER_ORDER[:2] == ["deepseek", "zai"], str(config.PROVIDER_ORDER[:4]))
check("custom rides last",
      config.PROVIDER_ORDER[-1] == "custom", str(config.PROVIDER_ORDER[-3:]))
for n in provider_health.NAMES:
    if n == "gemini":
        continue
    check(f"CHAT_SUFFIX has {n}", n in providers.CHAT_SUFFIX,
          providers.CHAT_SUFFIX.get(n, ""))

print("C. conf_for — the kv overrides serve the new members too")
db.kv_set("llm_deepseek_base", "https://my-deepseek-proxy.example.com")
conf = providers.conf_for("deepseek")
check("deepseek kv base override applied",
      conf.get("base") == "https://my-deepseek-proxy.example.com", conf.get("base"))
check("deepseek default model", conf.get("model") == "deepseek-chat")
db.kv_del("llm_deepseek_base")
db.kv_set("llm_custom_base", "http://127.0.0.1:9000")
db.kv_set("llm_custom_model", "vendor/mini-model")
conf = providers.conf_for("custom")
check("custom keyless gateway joins the chain",
      "custom" in providers.available_providers(), str(providers.available_providers()))
db.kv_del("llm_custom_base")
db.kv_del("llm_custom_model")
check("unconfigured custom leaves the chain",
      "custom" not in providers.available_providers())

print("P. probe routing — the DeepSeek ledger, the chat-ping fallback")


class FakeResp:
    def __init__(self, code, payload=None):
        self.status_code = code
        self._p = payload

    def json(self):
        if self._p is None:
            raise ValueError("not json")
        return self._p


class FakeClient:
    queue: list[FakeResp] = []
    posts: list[dict] = []
    last_url = ""

    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def get(self, url, headers=None, params=None):
        FakeClient.last_url = url
        return FakeClient.queue.pop(0)

    def post(self, url, headers=None, json=None):
        FakeClient.last_url = url
        FakeClient.posts.append({"url": url, "body": json or {}})
        return FakeClient.queue.pop(0)


_real_client = provider_health.httpx.Client
provider_health.httpx.Client = FakeClient
try:
    # DeepSeek: models list + the balance ledger
    FakeClient.queue = [FakeResp(200, {"data": [{"id": "deepseek-chat"},
                                                {"id": "deepseek-reasoner"}]}),
                        FakeResp(200, {"is_available": True,
                                       "balance_infos": [{"currency": "CNY",
                                                          "total_balance": "110.40",
                                                          "granted_balance": "0.00"}]})]
    r = provider_health.probe("deepseek", {"key": "sk-ds-test",
                                           "base": "https://api.deepseek.com",
                                           "model": "deepseek-chat"})
    check("deepseek 200 -> ok", r["status"] == "ok", r["detail"])
    check("deepseek ledger parsed: 110.40 CNY left",
          r["balance"] and abs(r["balance"]["remaining"] - 110.4) < 1e-9
          and r["balance"]["unit"] == "CNY",
          provider_health.fmt_balance(r["balance"]))
    check("deepseek detail carries the left line", "110.40 CNY left" in r["detail"],
          r["detail"])
    check("deepseek probe hit /user/balance", "/user/balance" in FakeClient.last_url,
          FakeClient.last_url)

    # DeepSeek without a reachable ledger: the lamp still goes green
    FakeClient.queue = [FakeResp(200, {"data": [{"id": "deepseek-chat"}]}),
                        FakeResp(403)]
    r = provider_health.probe("deepseek", {"key": "k", "base": "https://api.deepseek.com",
                                           "model": "m"})
    check("deepseek ledger failure is a bonus, not a gate",
          r["status"] == "ok" and r["balance"] is None, r["detail"])

    # zai: no model list (404) -> the honest 1-token chat ping
    FakeClient.queue = [FakeResp(404), FakeResp(200, {"choices": []})]
    r = provider_health.probe("zai", {"key": "k", "base": "https://api.z.ai/api/paas/v4",
                                      "model": "glm-4.6"})
    check("zai 404 models -> chat ping fired", len(FakeClient.posts) == 1
          and FakeClient.posts[0]["url"].endswith("/chat/completions"),
          FakeClient.posts[-1]["url"] if FakeClient.posts else "none")
    check("chat ping is tiny", FakeClient.posts[0]["body"].get("max_tokens") == 1
          and FakeClient.posts[0]["body"].get("model") == "glm-4.6",
          str(FakeClient.posts[0]["body"]))
    check("zai ping 200 -> ok", r["status"] == "ok", r["detail"])

    # custom: keyless loopback gateway, models answer first
    FakeClient.posts = []
    FakeClient.queue = [FakeResp(200, {"data": [{"id": "vendor/mini"}]})]
    r = provider_health.probe("custom", {"key": "", "no_key_required": True,
                                         "base": "http://127.0.0.1:9000",
                                         "model": "vendor/mini"})
    check("keyless custom gateway -> ok", r["status"] == "ok", r["detail"])
    check("custom with models served -> no ping", FakeClient.posts == [])

    FakeClient.queue = [FakeResp(401)]
    r = provider_health.probe("zai", {"key": "BAD", "base": "https://api.z.ai/api/paas/v4",
                                      "model": "glm-4.6"})
    check("401 -> auth_failed (models path)", r["status"] == "auth_failed", r["detail"])

    FakeClient.posts = []
    FakeClient.queue = [FakeResp(404), FakeResp(401)]
    r = provider_health.probe("custom", {"key": "BAD", "no_key_required": True,
                                         "base": "http://127.0.0.1:9000", "model": "m"})
    check("401 on the chat ping -> auth_failed", r["status"] == "auth_failed", r["detail"])

    r = provider_health.probe("custom", {"key": "", "no_key_required": True,
                                         "base": "", "model": ""})
    check("custom without a base -> not configured", r["ready"] is False, r["detail"])
finally:
    provider_health.httpx.Client = _real_client

print("G. budget — the monthly token budget (kv llm_budget_tokens)")
db.ex("DELETE FROM runs")
qid = db.ex("INSERT INTO agents(name, breed, status, daily_limit) VALUES('budget-hunter','aiki','active',5)")
db.ex("INSERT INTO runs(agent_id, mode, status, started_at, tokens, duration_ms) "
      "VALUES(?, 'run', 'ok', datetime('now','localtime','-2 hour'), 3000, 5)", [qid])
db.ex("INSERT INTO runs(agent_id, mode, status, started_at, tokens, duration_ms) "
      "VALUES(?, 'run', 'ok', datetime('now','localtime','-40 day'), 7000, 5)", [qid])
check("budget off by default", provider_health.budget()["on"] is False)
db.kv_set("llm_budget_tokens", "10000")
bud = provider_health.budget()
check("left = limit - 30d spend", bud["on"] and bud["limit"] == 10000
      and bud["used30"] == 3000 and bud["left"] == 7000, str(bud))
db.kv_set("llm_budget_tokens", "2000")
check("left floors at zero", provider_health.budget()["left"] == 0)
db.kv_set("llm_budget_tokens", "0")
check("0 turns the budget off", provider_health.budget()["on"] is False)
snap = provider_health.snapshot()
check("budget rides the snapshot", isinstance(snap.get("budget"), dict))

print("W. The web doors — catalog tour, CN save doors, budget save")
from fastapi.testclient import TestClient  # noqa: E402
from aia import security  # noqa: E402

security.set_admin("the-kernel-is-sacred-passphrase")
sess_token = security.new_session()
csrf = security.csrf_for_session(security.read_session(sess_token))
c = TestClient(app)
c.cookies.set(security.SESSION_COOKIE, sess_token, path=PANEL)

r = c.get(PANEL + "/welcome")
check("tour page renders the CN group first",
      r.status_code == 200 and "China cloud" in r.text, str(r.status_code))
check("the CN cards are in the grid",
      all(f'data-kind="{k}"' in r.text for k in ("deepseek", "zai", "qwen", "moonshot")))
check("the custom card is in the grid", 'data-kind="custom"' in r.text)
check("local presets ride the card data",
      "http://127.0.0.1:1234" in r.text and "Ollama" in r.text)
check("deepseek card carries the key desk",
      "platform.deepseek.com" in r.text)
check("group order in the HTML: cn before local before global before custom",
      r.text.index("China cloud") < r.text.index("Local · your machine")
      < r.text.index("Global cloud") < r.text.index("Any other LLM"))

fd = {"_csrf": csrf, "kind": "deepseek", "model": "deepseek-chat", "key": "", "base": ""}
r = c.post(PANEL + "/welcome/provider", data=fd, follow_redirects=False)
check("deepseek without a key -> bounced with an error",
      r.status_code in (302, 303) and "err=" in r.headers.get("location", ""),
      r.headers.get("location", ""))

fd = {"_csrf": csrf, "kind": "deepseek", "model": "deepseek-reasoner",
      "key": "sk-ds-live", "base": ""}
r = c.post(PANEL + "/welcome/provider", data=fd, follow_redirects=False)
check("deepseek saved from the tour", r.status_code in (302, 303)
      and db.kv_get("llm_deepseek_model") == "deepseek-reasoner"
      and crypto.decrypt(db.kv_get("llm_deepseek_key", "")) == "sk-ds-live",
      r.headers.get("location", ""))

fd = {"_csrf": csrf, "kind": "zai", "model": "glm-4.6", "key": "zkey",
      "base": "https://open.bigmodel.cn/api/paas/v4"}
r = c.post(PANEL + "/welcome/provider", data=fd, follow_redirects=False)
check("zai mainland base saved", r.status_code in (302, 303)
      and db.kv_get("llm_zai_base") == "https://open.bigmodel.cn/api/paas/v4",
      db.kv_get("llm_zai_base", ""))

fd = {"_csrf": csrf, "kind": "custom", "model": "", "key": "", "base": ""}
r = c.post(PANEL + "/welcome/provider", data=fd, follow_redirects=False)
check("custom without a base -> bounced", r.status_code in (302, 303)
      and "err=" in r.headers.get("location", ""))

fd = {"_csrf": csrf, "kind": "custom", "model": "vendor/mini-model",
      "key": "", "base": "http://127.0.0.1:9000"}
r = c.post(PANEL + "/welcome/provider", data=fd, follow_redirects=False)
check("keyless custom accepted (base + model)",
      r.status_code in (302, 303) and db.kv_get("llm_custom_model") == "vendor/mini-model"
      and db.kv_get("llm_custom_base") == "http://127.0.0.1:9000",
      r.headers.get("location", ""))

r = c.post(PANEL + "/welcome/test", data={"_csrf": csrf, "kind": "custom",
                                          "model": "", "key": "", "base": ""})
check("test door: custom without a base -> JSON down",
      r.status_code == 200 and r.json()["ok"] is False, r.text[:90])

r = c.get(PANEL + "/settings")
check("settings table carries the region badges", ">CN<" in r.text and ">LOCAL<" in r.text
      and ">CUSTOM<" in r.text)
check("settings table carries the key desks", "platform.deepseek.com" in r.text
      and "openrouter.ai/keys" in r.text)
check("settings carries the budget row", "llm_budget" in r.text and "token budget" in r.text)
check("settings shows the new chain order",
      "deepseek,zai,local" in r.text, "chain order line missing")

fd = {"_csrf": csrf, "llm_budget": "25000"}
for name in provider_health.NAMES:
    fd[f"{name}_model"] = ""
    fd[f"{name}_key"] = ""
    fd[f"{name}_base"] = ""
r = c.post(PANEL + "/settings/llm", data=fd, follow_redirects=False)
check("budget saved from Settings", r.status_code in (302, 303)
      and db.kv_get("llm_budget_tokens") == "25000", db.kv_get("llm_budget_tokens", ""))
snap = provider_health.snapshot()
check("the lamp snapshot carries the budget", snap["budget"]["limit"] == 25000
      and snap["budget_str"].endswith("tok left"), snap.get("budget_str", ""))

db.kv_del("llm_deepseek_model")
db.kv_del("llm_deepseek_key")
db.kv_del("llm_zai_base")
db.kv_del("llm_zai_key")
db.kv_del("llm_custom_base")
db.kv_del("llm_custom_model")
db.kv_del("llm_budget_tokens")

print()
if FAILED:
    print(f"FAILED ({len(FAILED)}): " + ", ".join(FAILED))
    sys.exit(1)
print("ALL GREEN — v1.8.2 dragon-lamp: CN tier, ledger, budget, catalog")
