"""TarelGo AIA — central configuration. Reads .env, provides constants."""
import os
import pathlib
import secrets

from dotenv import load_dotenv

ROOT = pathlib.Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")
load_dotenv()  # also pick up CWD .env if different


def env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip()


VERSION = "1.8.2"
ECOSYSTEM_URL = "https://tarelgo.com"
ECOSYSTEM_NAME = "TarelGo"

# --- Server ---
HOST = env("AIA_HOST", "127.0.0.1")
PORT = int(env("AIA_PORT", "8000"))
TIMEZONE = env("AIA_TIMEZONE", "UTC")

# --- Data locations ---
DATA_DIR = pathlib.Path(env("AIA_DATA_DIR", str(ROOT / "data"))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "aia.db"
MASTER_KEY_FILE = DATA_DIR / "master.key"
BACKUP_DIR = DATA_DIR / "backups"
BACKUP_DIR.mkdir(parents=True, exist_ok=True)

# --- Hidden admin panel ---
ADMIN_PATH = env("AIA_ADMIN_PATH", "").strip("/")
if not ADMIN_PATH:
    # No secret path configured: generate a random one for this run and warn.
    ADMIN_PATH = "panel-" + secrets.token_urlsafe(8)
    _WARN_NO_ADMIN_PATH = True
else:
    _WARN_NO_ADMIN_PATH = False

SESSION_TTL_MIN = max(5, int(env("AIA_SESSION_TTL_MIN", "30")))
# v0.3.5: "Keep me signed in" on the login form extends the admin session to
# this many days (default 30). 0 hides the checkbox and keeps short sessions.
SESSION_REMEMBER_DAYS = max(0, int(env("AIA_SESSION_REMEMBER_DAYS", "30")))
HTTPS_ONLY = env("AIA_HTTPS_ONLY", "0") == "1"
PUBLIC_URL = env("AIA_PUBLIC_URL", "")
IP_ALLOWLIST = [x for x in env("AIA_IP_ALLOWLIST", "").split(",") if x]

# --- LLM provider OR-chain ---
# v1.3.2 (pack wave 1.3.6): a LOCAL LLM server (Ollama / llama.cpp / vLLM /
# LM Studio) joins the chain when LOCAL_LLM_BASE_URL is set — an instance
# with zero cloud keys still runs its Patrols fully offline.
# v1.8.2 (dragon-lamp): the CN cloud tier heads the default chain — DeepSeek
# first, z.ai (GLM) second — then the local host, then the global flavors,
# then Qwen / Moonshot / OpenAI and the universal custom slot. Only
# CONFIGURED providers join the walk (a provider without a key/base is
# skipped), so a longer order costs nothing for old instances. Unset the env
# and the entries are skipped entirely: the behavior of earlier releases is
# preserved byte for byte.
PROVIDER_ORDER = [x for x in env("PROVIDER_ORDER",
            "deepseek,zai,local,gemini,groq,openrouter,qwen,moonshot,openai,custom").split(",") if x]
# v0.4.2: gemini-flash-latest regularly thinks for over a minute; the old
# hard 60s cap cut healthy completions mid-read ("The read operation timed
# out"). Default raised to 120s and configurable; the Settings page can
# override it at runtime (kv llm_timeout_sec).
LLM_TIMEOUT_SEC = max(10, int(env("LLM_TIMEOUT_SEC", "120")))
PROVIDERS = {
    # v1.8.2 (dragon-lamp) — the CN cloud tier. DeepSeek and z.ai head the
    # default chain; Qwen (DashScope) and Moonshot (Kimi) ride behind. All
    # four are OpenAI-compatible: POST {base}/chat/completions, GET /models
    # where the vendor serves one. Keys and models stay overridable from the
    # Settings page / the welcome tour (kv llm_<name>_*), same as before.
    "deepseek": {
        # platform.deepseek.com — the ledger door GET /user/balance lets the
        # panel lamp show the REMAINING balance (CNY or USD) without asking.
        "key": env("DEEPSEEK_API_KEY"),
        "model": env("DEEPSEEK_MODEL", "deepseek-chat"),
        "base": env("DEEPSEEK_BASE", "https://api.deepseek.com"),
    },
    "zai": {
        # z.ai — Zhipu's international GLM open platform. A mainland account
        # (open.bigmodel.cn) just overrides the base URL — same API shape.
        "key": env("ZAI_API_KEY"),
        "model": env("ZAI_MODEL", "glm-4.6"),
        "base": env("ZAI_BASE", "https://api.z.ai/api/paas/v4"),
    },
    "qwen": {
        # Alibaba DashScope, OpenAI-compatible mode. A CN account overrides
        # the base with https://dashscope.aliyuncs.com/compatible-mode/v1.
        "key": env("QWEN_API_KEY"),
        "model": env("QWEN_MODEL", "qwen-plus"),
        "base": env("QWEN_BASE", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"),
    },
    "moonshot": {
        # Moonshot AI (Kimi). A CN account overrides the base with
        # https://api.moonshot.cn/v1.
        "key": env("MOONSHOT_API_KEY"),
        "model": env("MOONSHOT_MODEL", "kimi-latest"),
        "base": env("MOONSHOT_BASE", "https://api.moonshot.ai/v1"),
    },
    "openai": {
        "key": env("OPENAI_API_KEY"),
        "model": env("OPENAI_MODEL", "gpt-4o-mini"),
        "base": env("OPENAI_BASE", "https://api.openai.com/v1"),
    },
    "custom": {
        # v1.8.2 — the universal slot: ANY OpenAI-compatible endpoint the
        # catalog does not name (SiliconFlow, MiniMax, Doubao/Ark, Hunyuan,
        # ERNIE/Qianfan v2, Mistral, xAI, DeepInfra, Together, Fireworks, a
        # self-hosted LiteLLM proxy…). Base + model REQUIRED, key optional
        # (keyless gateways welcome). No env default base — it is always set
        # from the panel (tour or Settings) and stored in the kv store.
        "key": env("CUSTOM_LLM_API_KEY"),
        "model": env("CUSTOM_LLM_MODEL", ""),
        "base": env("CUSTOM_LLM_BASE_URL"),
        "no_key_required": True,
    },
    "local": {
        # Ollama serves an OpenAI-compatible API and needs NO key; LM Studio
        # / vLLM / llama.cpp work the same way. Point LOCAL_LLM_BASE_URL at
        # the server root (http://127.0.0.1:11434 for stock Ollama) and pick
        # the model with LOCAL_LLM_MODEL (default llama3.1). An optional
        # LOCAL_LLM_API_KEY covers gated local gateways.
        "key": env("LOCAL_LLM_API_KEY"),
        "model": env("LOCAL_LLM_MODEL", "llama3.1"),
        "base": env("LOCAL_LLM_BASE_URL"),
        "no_key_required": True,
    },
    "gemini": {
        "key": env("GEMINI_API_KEY"),
        "model": env("GEMINI_MODEL", "gemini-2.5-flash"),
        "base": env("GEMINI_BASE", "https://generativelanguage.googleapis.com"),
    },
    "groq": {
        "key": env("GROQ_API_KEY"),
        "model": env("GROQ_MODEL", "llama-3.3-70b-versatile"),
        "base": env("GROQ_BASE", "https://api.groq.com"),
    },
    "openrouter": {
        "key": env("OPENROUTER_API_KEY"),
        # v0.4.2: meta-llama/llama-3.3-70b-instruct:free is no longer served
        # (404 since Nov 2026). Default moved to a Google free tier model that
        # OpenRouter actually serves; override via OPENROUTER_MODEL or the
        # Settings page.
        "model": env("OPENROUTER_MODEL", "google/gemma-4-31b-it:free"),
        "base": env("OPENROUTER_BASE", "https://openrouter.ai"),
    },
}

# --- Retention / maintenance ---
RUNS_RETENTION_DAYS = max(1, int(env("AIA_RUNS_RETENTION_DAYS", "30")))
TRASH_DAYS = max(1, int(env("AIA_TRASH_DAYS", "7")))
DEMO_SEED = env("AIA_DEMO_SEED", "1") == "1"
SCHEDULER_ON = env("AIA_SCHEDULER", "1") == "1"

# --- NEURO family taxonomy (AI model families) ---
# Categorization reference: top-10 world AI model families by public
# leaderboards (Artificial Analysis Intelligence Index, BenchLM frontier
# top-10, BenchLeader), verified on 2026-12-02. Edit freely as ratings move.
NEURO_FAMILIES = [
    "Anthropic",      # Claude Fable 5.2 — #1
    "OpenAI",         # GPT-6.2 Astra — #2
    "Google",         # Gemini 4 Neon/Carbon — #3
    "Moonshot AI",    # Kimi K3.1 Pro
    "Alibaba",        # Qwen4 Max
    "xAI",            # Grok 4.7
    "Tencent",        # Hunyuan Hy4
    "DeepSeek",       # V4.1 Flash
    "Zhipu",          # GLM-5.3
    "Mistral AI",     # Mistral Large 4
    "Other",
]
NEURO_FAMILIES_STAMP = "Top-10 world AI model families by rating, December 2026"

# --- Action tree vocabulary ---
TREE_OPS = ["THEN", "AND", "OR", "XOR", "IF", "NOT", "NOR", "NAND"]
# v0.3.4: depth is configurable (max 5); the per-run action fuse is a hard
# execution limit — a looping/zombie tree cannot burn quota or API credits.
TREE_MAX_DEPTH = max(1, min(5, int(env("AIA_TREE_MAX_DEPTH", "3"))))
TREE_MAX_ACTIONS = max(1, int(env("AIA_TREE_MAX_ACTIONS", "30")))

# --- AI safety (v0.4.2) -----------------------------------------------------
# Watchdog: a single action may never hold the engine longer than this.
# A hung action fails loudly and the engine moves on (the abandoned worker
# thread dies when its own HTTP timeout fires — every outbound call in AIA
# carries one). Keep it >= LLM_TIMEOUT_SEC x providers if you want full
# OR-chains to always be able to finish.
ACTION_WATCHDOG_SEC = max(10, int(env("AIA_ACTION_WATCHDOG_SEC", "240")))
# 429 respect: when Discourse answers Too Many Requests, the action reads
# Retry-After and pauses at most this long, then retries ONCE. A bigger
# demand fails the action instead of hammering the server. 0 disables the
# wait (the action fails immediately with the server's demand in the detail).
RETRY_AFTER_MAX_SEC = max(0, int(env("AIA_RETRY_AFTER_MAX_SEC", "120")))

# --- The conversation guard (v0.8.0) ----------------------------------------
# The pride talking to itself is the classic forum-swarm failure mode: two
# AIKI answer each other faster than any human can read. The guard rides the
# pub_dedup ledger (every real publish of this instance is already there):
#   PRIDE_COOLDOWN_MIN  — discourse_post_reply skips (ok=true) when ANY agent
#       of this instance posted into the SAME topic less than N minutes ago
#       (the last speaker may well be a fellow AIKI). Default 45; 0 disables.
#       A human Approve on a propose-mode reply overrides the cooldown —
#       the human verdict wins.
#   PRIDE_MAX_PER_TOPIC — default cap on replies per agent per topic per day
#       (0 = off, set it per action with max_per_topic). Exceeding fails
#       loudly with an event-bell warning, like max_per_day.
PRIDE_COOLDOWN_MIN = max(0, int(env("AIA_PRIDE_COOLDOWN_MIN", "45")))
PRIDE_MAX_PER_TOPIC = max(0, int(env("AIA_PRIDE_MAX_PER_TOPIC", "0")))

# --- Plugins (v0.3.0) ---
# Master switch: AIA_PLUGINS=0 hard-disables the whole plugin system.
PLUGINS_ON = env("AIA_PLUGINS", "1") == "1"
PLUGINS_DIR = pathlib.Path(env("AIA_PLUGINS_DIR", str(ROOT / "plugins"))).resolve()
PLUGIN_API_VERSION = "2.3"          # 2.3 (v1.3.3): sandbox — an OPTIONAL per-manifest out-of-process mode (sandbox: true → separate Python child, rlimits MemoryMax/CPUQuota/FSIZE, PEP 578 audit-hook jail for fs/socket/subprocess/aia-imports, JSON stdin/stdout IPC, per-call wall-clock kill, secrets only via the stdin handshake; sandbox plugins take actions + events, never hook-chain hooks; fail-loud when the subsystem is unavailable). 2.2 (v0.8.0): ctx.pride_control — a pride-permitted plugin (telegram-link) may read the kill switch and paused squads and flip them from chat (/stop, /go, /squad); additive, read-or-set, always audited in the event bell. 2.1 (v0.7.0): provider_select — one new OPTIONAL decision point in the LLM call path: a plugin may answer with a complete dynamic provider spec (kind/base_url/model/key/params, plus fallbacks) and the kernel serves the call through it before falling back to the built-in OR-chain; internal security traffic (meta._internal) bypasses it like every other hook. 2.0 (v0.6.0): security extension points — kernel hooks (before/after llm+tool), the event bus, data provenance, wait_approval as a plugin primitive, per-plugin failure policy (on_failure), manifest fields priority/hooks/events/default_on/provides_ui_config; 1.4: ingest (inbound webhooks -> on_ingest hook); 1.3: tasks (submit/status) + pride (roster); 1.2: per-key tooltips (tip:) in config; 1.1: config keys + approvals transport
# v0.4.5 (API 1.3): a plugin with permissions.tasks may create REAL tasks in
# the kernel (and read their runs). A chatty MCP host must not be able to
# flood the pride with work, so submissions are capped per plugin per day.
PLUGIN_TASKS_PER_DAY = max(1, int(env("AIA_PLUGIN_TASKS_PER_DAY", "50")))
# v0.5.0 (API 1.4): a plugin with permissions.ingest receives inbound
# webhooks on the public /ingest/<name> endpoint (one shared door, per-plugin
# bearer key). The door itself stays tight: body size cap + per-plugin daily
# counter, so a webhook storm can never flood the pride or the disk.
PLUGIN_INGEST_BODY_CAP = max(1024, int(env("AIA_PLUGIN_INGEST_BODY_CAP", str(64 * 1024))))
PLUGIN_INGESTS_PER_DAY = max(1, int(env("AIA_PLUGIN_INGESTS_PER_DAY", "500")))
# Hooks must answer within these budgets; a hung hook degrades the plugin,
# never the kernel.
PLUGIN_HOOK_TIMEOUT_S = max(2, int(env("AIA_PLUGIN_HOOK_TIMEOUT", "15")))
PLUGIN_ACTION_TIMEOUT_S = max(2, int(env("AIA_PLUGIN_ACTION_TIMEOUT", "20")))
PLUGIN_TASK_NAME_CAP = 120          # max chars of a plugin-submitted task name
# v1.3.3 (API 2.3): the plugin sandbox — an OPTIONAL out-of-process mode for
# plugins whose manifest declares sandbox: true. Master switch first: with
# AIA_SANDBOX=0 a sandbox plugin REFUSES to load (fail-loud, never a quiet
# in-process fallback). The rlimits are the MemoryMax/CPUQuota/FSIZE caps of
# the child process (breach = SIGKILL/SIGXCPU = plugin degraded, kernel
# untouched). The per-call wall-clock fuse reuses PLUGIN_HOOK_TIMEOUT_S /
# PLUGIN_ACTION_TIMEOUT_S — the same budgets an in-process plugin has.
SANDBOX_ON = env("AIA_SANDBOX", "1") == "1"
SANDBOX_MAX_MB = max(32, int(env("AIA_SANDBOX_MAX_MB", "256")))     # RLIMIT_AS
SANDBOX_CPU_SEC = max(2, int(env("AIA_SANDBOX_CPU_SEC", "60")))     # RLIMIT_CPU
SANDBOX_FSIZE_MB = max(1, int(env("AIA_SANDBOX_FSIZE_MB", "64")))   # RLIMIT_FSIZE
# v1.3.3 contract names (tests and docs read these; AIA_PLUGIN_SANDBOX*
# wins when set, otherwise the values above apply):
PLUGIN_SANDBOX_ON = env("AIA_PLUGIN_SANDBOX",
                        "1" if SANDBOX_ON else "0") == "1"
PLUGIN_SANDBOX_MEMORY_MB = max(32, int(env("AIA_PLUGIN_SANDBOX_MEMORY_MB",
                                           str(SANDBOX_MAX_MB))))
PLUGIN_SANDBOX_CPU_SEC = max(2, int(env("AIA_PLUGIN_SANDBOX_CPU_SEC",
                                        str(SANDBOX_CPU_SEC))))
# v0.6.0 (API 2.0): security hook chain. Every security plugin hook answers
# within the same budget as ordinary hooks; a chain is a sequence of such
# calls, so AIA_SECURITY_HOOK_TIMEOUT keeps each ONE bounded. The event bus
# never blocks: subscribers run inline with crash isolation (see
# aia/plugins/events.py).
SECURITY_HOOK_TIMEOUT_S = max(1, int(env("AIA_SECURITY_HOOK_TIMEOUT", "10")))

# --- Skills & external agent API (v0.9.99) ----------------------------------
# Brand note (v0.9.99): flags of NEW, externally visible subsystems carry the
# TARELGO_ prefix so operators and third parties always see whose standard
# they are configuring. Pre-existing internal flags keep their AIA_ names for
# upgrade compatibility.
# Skills are DATA (SKILL.md bundles), never code: the kernel only verifies,
# stores and serves them. TARELGO_SKILLS=0 hard-disables the whole subsystem.
SKILLS_ON = env("TARELGO_SKILLS", "1") == "1"
# OAuth 2.1 + PKCE for external agents (the /api/v1 doors). TARELGO_OAUTH=0
# closes every OAuth route — use it to stand the bridge down in one flag.
OAUTH_ON = env("TARELGO_OAUTH", "1") == "1"
OAUTH_ACCESS_TTL_MIN = max(1, int(env("TARELGO_OAUTH_ACCESS_TTL_MIN", "15")))
OAUTH_REFRESH_TTL_DAYS = max(1, int(env("TARELGO_OAUTH_REFRESH_TTL_DAYS", "14")))
OAUTH_MAX_TOKENS_PER_CLIENT_DAY = max(1, int(env("TARELGO_OAUTH_TOKENS_PER_DAY", "20")))
OAUTH_MAX_API_CALLS_DAY = max(1, int(env("TARELGO_OAUTH_API_CALLS_PER_DAY", "300")))
# TarelGo Forge — the visual plugin constructor (the /forge panel page, served
# from plugins/plugin-forge when the plugin is enabled). TARELGO_FORGE=0 hides
# the whole surface in one flag.
FORGE_ON = env("TARELGO_FORGE", "1") == "1"

# --- Ingest endpoint (v0.5.0, Plugin API 1.4) ---
# Public base URL shown on the Plugins page for copy-paste webhook URLs
# (Discourse, GitHub, generic hubs). Empty = the panel builds it from the
# incoming request's own host.
INGEST_PUBLIC_BASE = env("AIA_INGEST_PUBLIC_BASE").rstrip("/")

# --- Telegram setup wizard (v0.3.4) ---
# Public Bot API base. Point it at a self-hosted bot api server or a stub for
# air-gapped testing; the transport plugin telegram-approval keeps using
# api.telegram.org, while telegram-link (v0.5.0) follows this base.
TG_API_BASE = env("AIA_TG_API_BASE", "https://api.telegram.org").rstrip("/")
TG_SETUP_NONCE_TTL_MIN = max(5, int(env("AIA_TG_SETUP_TTL_MIN", "15")))

# --- Human-in-the-loop approvals (v0.3.0) ---
# A pending wait_approval older than this expires nightly and counts as
# REJECTED (fail-safe: silence never approves an action).
APPROVAL_TTL_HOURS = max(1, int(env("AIA_APPROVAL_TTL_HOURS", "48")))

BREEDS = {"aia": "AIA", "aiki": "AIKI", "neuro": "NEURO"}
AGENT_STATUSES = ["active", "paused", "quarantine", "archived"]
RUN_STATUSES = ["ok", "fail", "waiting"]  # waiting = paused on wait_approval
# Auto-quarantine an AIKI after this many consecutive failures. Configurable
# so testers can lower/raise it without touching the code (v0.3.6).
RUNAWAY_FAIL_STREAK = max(1, int(env("AIA_FAIL_STREAK", "3")))

# --- Internal networks (v0.3.6) -------------------------------------------
# AIA runs next to the rest of TarelGo on the same VPS: Discourse in Docker
# on 127.0.0.1:8800, other microservices on 172.16.0.0/12. Connects marked
# network='internal' may call loopback/private targets without listing every
# IP in the whitelist. AIA_ALLOW_INTERNAL_NETWORKS=0 hard-disables the escape
# hatch server-wide (strict 'public' semantics for every connect).
ALLOW_INTERNAL_NETWORKS = env("AIA_ALLOW_INTERNAL_NETWORKS", "1") == "1"

# --- Auto-quarantine (v0.3.6) ---------------------------------------------
# AIA_AUTO_QUARANTINE=0 disables the automatic quarantine entirely (the
# Settings toggle does the same at runtime via the kv store).
AUTO_QUARANTINE = env("AIA_AUTO_QUARANTINE", "1") == "1"

# --- TarelGo Ecosystem Connector (v0.4.0) ----------------------------------
# Bearer token AIA presents to TarelGo Gate AI (the ecosystem API gateway).
# Connects with service_type='tarelgo_gate' use it automatically when no
# per-connect secret is stored: AIA -> Gate AI proxy -> Discourse/internal
# microservices, so AIA never needs the inner Host header or local ports.
SERVICE_TOKEN = env("AIA_SERVICE_TOKEN")

# --- The Pride (v0.4.2) ------------------------------------------------------
# The herd grew up: an intentional family, not livestock. Role names are
# display-only (the DB and API keep the breed column for compatibility).
BREED_ROLES = {
    "aia": "Prime (Manager)",
    "aiki": "Hunter (Worker)",
    "neuro": "Advisor (Thinker)",
}

# ---------------------------------------------------------------------------
# TarelGo Federation Infrastructure (TGF) — R1 scope, AIA 1.1.0 (TGF spec v2.5 §12).
# IDs + federation core DATA, no network. Every externally visible flag of
# this subsystem carries the TARELGO_ prefix (brand policy, v0.9.99+).
# ---------------------------------------------------------------------------

def _mode(key: str, default: str, allowed: tuple) -> str:
    val = env(key, default).lower()
    if val not in allowed:
        raise ValueError(f"{key}={val!r} is invalid — allowed: {'|'.join(allowed)}")
    return val


def _int(key: str, default: int, lo: int = 0, hi: int = 10 ** 9) -> int:
    try:
        return max(lo, min(hi, int(env(key, str(default)))))
    except ValueError:
        return default


# off  = Local only: IDs are generated, the federation core is not in use.
# preview = IDs + federation core data (draft federation, certificates,
#           ledger, UI). Network stays closed: hub.enabled / ways_hub.enabled
#           are forbidden and tarelgo-hub / ways-pro refuse to enable.
# core = the AIA 2.0 Federation Core — in 1.1.0 every arm attempt raises
#        FederationModeError("available in 2.0") (§1 mode table).
# v1.2.0: preview is the safe default (local federation data, NO network
# doors); core turns the TarelGo Hub network on (/.well-known + /hub/v1).
FEDERATION_MODE = _mode("TARELGO_FEDERATION_MODE", "preview", ("off", "preview", "core"))
# v1.2.0: the federation plugins (tarelgo-hub, diagnostics-station) ship
# installed but DISABLED (default_on: false) and are enabled by the owner
# on the Plugins page. The 1.1.0 draft-era enable blocklist is gone: this
# kernel IS the Federation Core. (The empty tuple keeps any external
# references import-safe.)
FEDERATION_CORE_PLUGINS = ()

# Identity / keys (§4)
TARELGO_CREATOR_UID = env("TARELGO_CREATOR_UID")                    # the Architector's UID
TARELGO_CREATOR_PUBKEY = env("TARELGO_CREATOR_PUBKEY")              # creator.key PUBLIC half (PEM), offline private half
TARELGO_CREATOR_PUBKEY_FILE = env("TARELGO_CREATOR_PUBKEY_FILE")    # ...or a path to the pinned public PEM
TARELGO_APPROVAL_KEY_PATH = env("TARELGO_APPROVAL_KEY_PATH", str(DATA_DIR / "approval.key"))
TARELGO_BACKUP_KEY_PATH = env("TARELGO_BACKUP_KEY_PATH", str(DATA_DIR / "backup.key"))
TARELGO_KEY_COEXISTENCE_HOURS = _int("TARELGO_KEY_COEXISTENCE_HOURS", 72, 1, 24 * 30)
TARELGO_CLONE_CHALLENGE_TIMEOUT = _int("TARELGO_CLONE_CHALLENGE_TIMEOUT", 5, 1, 60)
TARELGO_NTP_SERVERS = env("TARELGO_NTP_SERVERS")                    # 2.0 time sync source list

# Federation references (§12) — read-only context in R1; the generated IDs
# always win locally, a mismatch is a loud warning, never a silent override.
TARELGO_TGA = env("TARELGO_TGA")
TARELGO_FEDERATION = env("TARELGO_FEDERATION")
TARELGO_FEDERATION_CERT = env("TARELGO_FEDERATION_CERT")
TARELGO_FEDERATION_ROLE = env("TARELGO_FEDERATION_ROLE")
TARELGO_FEDERATION_NAME = env("TARELGO_FEDERATION_NAME")            # default name for the draft
TARELGO_FEDERATION_PUBLISH = env("TARELGO_FEDERATION_PUBLISH", "0") == "1"
TARELGO_FEDERATION_QUOTAS = env("TARELGO_FEDERATION_QUOTAS")
TARELGO_CROSS_FED_REVOKE = _mode("TARELGO_CROSS_FED_REVOKE", "local", ("local", "mirror"))

# Hub (2.0) — accepted config, refused execution in R1
TARELGO_HUB_URL = env("TARELGO_HUB_URL")
TARELGO_HUB_TRANSPORT = _mode("TARELGO_HUB_TRANSPORT", "direct", ("direct", "relay", "mesh"))
TARELGO_HUB_DRAIN_SEC = _int("TARELGO_HUB_DRAIN_SEC", 30, 0, 600)
# Ways Hub (v1.3.0, TGF §7-§8) — external participants (tgw_) arrive ONLY
# through a steward invitation; publication is opt-in (the flag below).
TARELGO_WAYS_HUB_ENABLED = env("TARELGO_WAYS_HUB_ENABLED", "0") == "1"
TARELGO_WAYS_HUB_PORT = _int("TARELGO_WAYS_HUB_PORT", 0, 0, 65535)   # unused: doors ride the main app
TARELGO_WAYS_HUB_PUBLISH = env("TARELGO_WAYS_HUB_PUBLISH", "0") == "1"
TARELGO_WAYS_INVITE_TTL_H = _int("TARELGO_WAYS_INVITE_TTL_H", 72, 1, 24 * 30)
TARELGO_WAYS_APIKEY_TTL_DAYS = _int("TARELGO_WAYS_APIKEY_TTL_DAYS", 90, 1, 3650)
TARELGO_WAYS_CODE_TTL_SEC = _int("TARELGO_WAYS_CODE_TTL_SEC", 600, 30, 600)   # spec: <= 10 min
TARELGO_WAYS_ACCESS_TTL_MIN = _int("TARELGO_WAYS_ACCESS_TTL_MIN", 15, 1, 60)
TARELGO_WAYS_REFRESH_TTL_DAYS = _int("TARELGO_WAYS_REFRESH_TTL_DAYS", 14, 1, 365)
TARELGO_WAYS_KEY_GRACE_SEC = _int("TARELGO_WAYS_KEY_GRACE_SEC", 300, 0, 86400)
TARELGO_WAYS_MAX_CALLS_DAY = _int("TARELGO_WAYS_MAX_CALLS_DAY", 300, 1, 10 ** 6)
TARELGO_GATE_AI_PROXY_URL = env("TARELGO_GATE_AI_PROXY_URL")        # Ecosystem Connector (§8)

# Replay / revocation / discovery (2.0 budgets — the kernel already carries them)
TARELGO_REPLAY_MAX_AGE = _int("TARELGO_REPLAY_MAX_AGE", 300, 10, 3600)
TARELGO_REPLAY_MAX_SKEW = _int("TARELGO_REPLAY_MAX_SKEW", 60, 1, 600)
TARELGO_REVOCATION_CACHE_TTL = _int("TARELGO_REVOCATION_CACHE_TTL", 300, 10, 3600)
TARELGO_JOIN_RATE_LIMIT = env("TARELGO_JOIN_RATE_LIMIT", "10/min")
TARELGO_VERIFY_RATE_LIMIT = env("TARELGO_VERIFY_RATE_LIMIT", "60/min")
TARELGO_REVOCATION_RATE_LIMIT = env("TARELGO_REVOCATION_RATE_LIMIT", "60/min")
TARELGO_DISCOVERY_MIN_INTERVAL = env("TARELGO_DISCOVERY_MIN_INTERVAL", "30s")

# Ledger + observability (§10, §12)
TARELGO_LEDGER_BACKEND = env("TARELGO_LEDGER_BACKEND", "sqlite")
TARELGO_LEDGER_READ_BACKEND = env("TARELGO_LEDGER_READ_BACKEND", "sqlite")
TARELGO_LEDGER_MIGRATE_MODE = env("TARELGO_LEDGER_MIGRATE_MODE", "auto")
TARELGO_LEDGER_RETENTION_DAYS = _int("TARELGO_LEDGER_RETENTION_DAYS", 90, 1, 3650)
TARELGO_SCHEDULER_MAX_WORKERS = _int("TARELGO_SCHEDULER_MAX_WORKERS", 4, 1, 64)
TARELGO_LOG_LEVEL = _mode("TARELGO_LOG_LEVEL", "audit", ("audit", "security", "debug"))
