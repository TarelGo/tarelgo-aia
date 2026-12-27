"""TarelGo AIA 1.8.2 — the provider catalog: ONE list the tour and the
Settings page both render, so they can never drift apart.

The owner's priority order is baked in (dragon-lamp release): the CN cloud
tier first — DeepSeek (the key the owner already bought) and z.ai (GLM) —
then the LOCAL host with one-click server presets, then the global cloud
flavors, and finally the universal CUSTOM slot: any OpenAI-compatible base
URL the catalog does not name (SiliconFlow, MiniMax, Doubao/Ark, Hunyuan,
ERNIE/Qianfan, Mistral, xAI, DeepInfra, Together, Fireworks, LiteLLM…).

Every entry carries what the UI needs and nothing else:
  kind       — the chain member id (must exist in config.PROVIDERS)
  region     — cn | local | global | custom (drives the group + the badge)
  label      — short display name
  blurb      — one line under the card title (tooltip carries the rest)
  tip        — the card tooltip (why pick it, what it costs)
  model      — the default model id the form pre-fills
  models     — a few alternates shown as hints
  base       — the vendor's default base URL ("" = none, custom only)
  needs_base — True when the form must not be saved without a base
  key_url    — where the key is issued ("" = no key needed)
  key_label  — human text for the key link
  presets    — one-click base/model pairs (local servers)
"""
from .. import config

GROUPS = (
    ("cn", "China cloud", "The owner's priority tier — DeepSeek and z.ai head "
     "the default OR-chain; Qwen and Kimi ride behind."),
    ("local", "Local · your machine", "Zero cost, fully offline, no key — the "
     "pride thinks on your own hardware."),
    ("global", "Global cloud", "The worldwide flavors: generous free tiers and "
     "one-key-many-models gateways."),
    ("custom", "Any other LLM", "The universal slot: any OpenAI-compatible "
     "endpoint — the catalog cannot name them all."),
)

CATALOG: dict[str, dict] = {
    "deepseek": {
        "kind": "deepseek", "region": "cn", "label": "DEEPSEEK",
        "blurb": "deepseek-chat / deepseek-reasoner · very cheap, very strong.",
        "tip": "DeepSeek — the key the owner already bought. The lamp shows "
               "the REMAINING balance (CNY/USD) straight from the "
               "/user/balance ledger. Get the key at platform.deepseek.com.",
        "model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "base": "https://api.deepseek.com", "needs_base": False,
        "key_url": "https://platform.deepseek.com",
        "key_label": "platform.deepseek.com",
        "presets": [],
    },
    "zai": {
        "kind": "zai", "region": "cn", "label": "Z.AI · GLM",
        "blurb": "glm-4.6 / glm-4.5-air · Zhipu's international platform.",
        "tip": "z.ai (Zhipu GLM). A mainland account (open.bigmodel.cn) uses "
               "the same API — just change the base URL. Get the key in the "
               "z.ai model-api console.",
        "model": "glm-4.6",
        "models": ["glm-4.6", "glm-4.5-air", "glm-4.5-flash"],
        "base": "https://api.z.ai/api/paas/v4", "needs_base": False,
        "key_url": "https://z.ai/model-api",
        "key_label": "z.ai model-api console",
        "presets": [
            {"label": "mainland · bigmodel.cn",
             "base": "https://open.bigmodel.cn/api/paas/v4"},
        ],
    },
    "qwen": {
        "kind": "qwen", "region": "cn", "label": "QWEN · DashScope",
        "blurb": "qwen-plus / qwen-max · Alibaba Cloud.",
        "tip": "Alibaba DashScope (OpenAI-compatible mode). A CN account "
               "switches the base to dashscope.aliyuncs.com. Key from the "
               "Bailian console.",
        "model": "qwen-plus",
        "models": ["qwen-plus", "qwen-max", "qwen-flash"],
        "base": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "needs_base": False,
        "key_url": "https://bailian.console.alibabacloud.com",
        "key_label": "Bailian console",
        "presets": [
            {"label": "CN mainland",
             "base": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
        ],
    },
    "moonshot": {
        "kind": "moonshot", "region": "cn", "label": "MOONSHOT · KIMI",
        "blurb": "kimi-latest · long context, CN favorite.",
        "tip": "Moonshot AI (Kimi). A CN account switches the base to "
               "api.moonshot.cn. Key from the Moonshot platform.",
        "model": "kimi-latest",
        "models": ["kimi-latest", "kimi-k2-turbo-preview", "moonshot-v1-8k"],
        "base": "https://api.moonshot.ai/v1", "needs_base": False,
        "key_url": "https://platform.moonshot.ai",
        "key_label": "platform.moonshot.ai",
        "presets": [
            {"label": "CN mainland", "base": "https://api.moonshot.cn/v1"},
        ],
    },
    "local": {
        "kind": "local", "region": "local", "label": "LOCAL HOST",
        "blurb": "Ollama / LM Studio / vLLM / llama.cpp — no key, offline.",
        "tip": "Your own machine, zero cost, fully offline. No API key "
               "needed — the base URL IS the configuration. One click below "
               "fills the stock port of each server.",
        "model": "llama3.1",
        "models": ["llama3.1", "qwen2.5:7b", "deepseek-r1:8b"],
        "base": "http://127.0.0.1:11434", "needs_base": True,
        "key_url": "", "key_label": "",
        "presets": [
            {"label": "Ollama", "base": "http://127.0.0.1:11434",
             "model": "llama3.1"},
            {"label": "LM Studio", "base": "http://127.0.0.1:1234",
             "model": ""},
            {"label": "llama.cpp", "base": "http://127.0.0.1:8080",
             "model": ""},
            {"label": "vLLM", "base": "http://127.0.0.1:8000", "model": ""},
        ],
    },
    "gemini": {
        "kind": "gemini", "region": "global", "label": "GEMINI",
        "blurb": "gemini-2.5-flash · generous free tier.",
        "tip": "Google AI Studio key (aistudio.google.com) — a generous free "
               "tier. The model may think for over a minute: the 120s call "
               "timeout already accounts for it.",
        "model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "base": "https://generativelanguage.googleapis.com",
        "needs_base": False,
        "key_url": "https://aistudio.google.com",
        "key_label": "aistudio.google.com",
        "presets": [],
    },
    "groq": {
        "kind": "groq", "region": "global", "label": "GROQ",
        "blurb": "llama-3.3-70b · free tier, extremely fast.",
        "tip": "Groq console key (console.groq.com) — LPU inference, the "
               "fastest free tokens on the market.",
        "model": "llama-3.3-70b-versatile",
        "models": ["llama-3.3-70b-versatile", "llama-3.1-8b-instant"],
        "base": "https://api.groq.com", "needs_base": False,
        "key_url": "https://console.groq.com",
        "key_label": "console.groq.com",
        "presets": [],
    },
    "openrouter": {
        "kind": "openrouter", "region": "global", "label": "OPENROUTER",
        "blurb": "one key, hundreds of models, :free included.",
        "tip": "One key, hundreds of models — free :free models included. "
               "The lamp reads the key ledger and shows the credits LEFT.",
        "model": "google/gemma-4-31b-it:free",
        "models": ["google/gemma-4-31b-it:free", "deepseek/deepseek-chat:free"],
        "base": "https://openrouter.ai", "needs_base": False,
        "key_url": "https://openrouter.ai/keys",
        "key_label": "openrouter.ai/keys",
        "presets": [],
    },
    "openai": {
        "kind": "openai", "region": "global", "label": "OPENAI",
        "blurb": "gpt-4o-mini · the classic, pay as you go.",
        "tip": "The classic OpenAI platform. gpt-4o-mini is the cheap "
               "workhorse; override the model for anything bigger.",
        "model": "gpt-4o-mini",
        "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
        "base": "https://api.openai.com/v1", "needs_base": False,
        "key_url": "https://platform.openai.com/api-keys",
        "key_label": "platform.openai.com",
        "presets": [],
    },
    "custom": {
        "kind": "custom", "region": "custom", "label": "CUSTOM",
        "blurb": "any OpenAI-compatible URL — the universal slot.",
        "tip": "Any OpenAI-compatible endpoint the catalog does not name: "
               "SiliconFlow, MiniMax, Doubao/Ark, Hunyuan, ERNIE/Qianfan v2, "
               "Mistral, xAI, DeepInfra, Together, Fireworks, a self-hosted "
               "LiteLLM proxy… Base + model required, key optional.",
        "model": "",
        "models": [],
        "base": "", "needs_base": True,
        "key_url": "", "key_label": "",
        "presets": [],
    },
}


def group_of(kind: str) -> str:
    """Region id of a chain member ('cn' / 'local' / 'global' / 'custom');
    unknown members degrade to 'custom' so a late addition still renders."""
    return CATALOG.get(kind, {}).get("region", "custom")


def ordered() -> list[dict]:
    """Catalog rows in GROUPS order — the render order of the tour grid.
    Each row carries both ids: `kind` (the chain member) and `name` (the
    same value, so template loops can treat every row uniformly)."""
    out = []
    for region, _title, _sub in GROUPS:
        for kind, row in CATALOG.items():
            if row["region"] == region:
                r = dict(row)
                r["name"] = kind
                out.append(r)
    return out


def configured() -> list[str]:
    """Chain members that actually join the walk right now (a key, or a
    keyless base+model pair). Mirrors providers.available_providers() but
    tolerant: it never raises and never depends on the db layer."""
    out = []
    for name in config.PROVIDER_ORDER:
        try:
            from ..engine import providers
            conf = providers.conf_for(name)
        except Exception:  # noqa: BLE001 — catalog must render even half-broken
            conf = {}
        if conf.get("key") or (conf.get("no_key_required")
                               and conf.get("base") and conf.get("model")):
            out.append(name)
    return out


def check() -> list[str]:
    """Startup / test consistency check: every chain member has a catalog
    row, every catalog row has a config entry and a known region."""
    problems = []
    for name in config.PROVIDER_ORDER:
        if name not in CATALOG:
            problems.append(f"chain member without a catalog row: {name}")
    for kind, row in CATALOG.items():
        if kind not in config.PROVIDERS:
            problems.append(f"catalog row without a config entry: {kind}")
        if row["region"] not in ("cn", "local", "global", "custom"):
            problems.append(f"bad region for {kind}: {row['region']}")
    return problems
