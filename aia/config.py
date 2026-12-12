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


VERSION = "0.4.5"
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
PROVIDER_ORDER = [x for x in env("PROVIDER_ORDER", "gemini,groq,openrouter").split(",") if x]
# v0.4.2: gemini-flash-latest regularly thinks for over a minute; the old
# hard 60s cap cut healthy completions mid-read ("The read operation timed
# out"). Default raised to 120s and configurable; the Settings page can
# override it at runtime (kv llm_timeout_sec).
LLM_TIMEOUT_SEC = max(10, int(env("LLM_TIMEOUT_SEC", "120")))
PROVIDERS = {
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

# --- Plugins (v0.3.0) ---
# Master switch: AIA_PLUGINS=0 hard-disables the whole plugin system.
PLUGINS_ON = env("AIA_PLUGINS", "1") == "1"
PLUGINS_DIR = pathlib.Path(env("AIA_PLUGINS_DIR", str(ROOT / "plugins"))).resolve()
PLUGIN_API_VERSION = "1.3"          # 1.3: tasks (submit/status) + pride (roster) capabilities; 1.2: per-key tooltips (tip:) in config; 1.1: config keys + approvals transport
# v0.4.5 (API 1.3): a plugin with permissions.tasks may create REAL tasks in
# the kernel (and read their runs). A chatty MCP host must not be able to
# flood the pride with work, so submissions are capped per plugin per day.
PLUGIN_TASKS_PER_DAY = max(1, int(env("AIA_PLUGIN_TASKS_PER_DAY", "50")))
# Hooks must answer within these budgets; a hung hook degrades the plugin,
# never the kernel.
PLUGIN_HOOK_TIMEOUT_S = max(2, int(env("AIA_PLUGIN_HOOK_TIMEOUT", "15")))
PLUGIN_ACTION_TIMEOUT_S = max(2, int(env("AIA_PLUGIN_ACTION_TIMEOUT", "20")))
PLUGIN_TASK_NAME_CAP = 120          # max chars of a plugin-submitted task name

# --- Telegram setup wizard (v0.3.4) ---
# Public Bot API base. Point it at a self-hosted bot api server or a stub for
# air-gapped testing; the transport plugin itself always uses api.telegram.org.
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
