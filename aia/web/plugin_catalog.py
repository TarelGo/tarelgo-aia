"""TarelGo AIA — plugin fleet catalog: categories + the system shelf.

UI-only metadata for the Plugin Deck (the plugins dashboard). The kernel
manifest schema (aia/plugins/spec.py) is a closed set: an unknown key in
plugin.yaml fails the load of every plugin, so category/system flags live
HERE, next to the dashboard, not in the manifests. Zero kernel changes,
zero manifest changes — the deck simply consults this map at render time.

Taxonomy (deck shelves, in display order):
  system         — security guards, resource governors, identity core:
                   always the top shelf, disabling asks for confirmation
  channel        — Channels & HITL: messengers, email, webhooks, mobile
  action         — Actions & Connects: publishers, commenters, tool
                   bridges, research, files, voice, tunnels
  observability  — Observability: diagnostics, station, sigil ecosystem
  composition    — Composition: composer, broadcast, eval harness
  registry       — Registry & Ecosystem: forge, hub/federation, Ways
  other          — everything else (the fallback shelf)

A plugin name that is missing from CATEGORY_MAP renders under `other`
and is never treated as system — the deck stays correct on a fresh
checkout even before this file catches up with a new plugin.

Pure data on purpose: no aia.* imports, so the contract suite can load
this file standalone (python3 tests/test_plugins_deck.py, no kernel).
"""

from __future__ import annotations

# --------------------------------------------------------------- taxonomy
CATEGORY_LABELS: dict[str, dict] = {
    "system": {
        "title": "System",
        "blurb": "Security, identity and resource guards — the ship's keel. "
                 "Enabled by default; disabling one asks for confirmation.",
        "locked": True,
    },
    "channel": {
        "title": "Channels & HITL",
        "blurb": "Transports: messengers, email, webhooks, mobile bridge — "
                 "where approvals and messages flow.",
    },
    "action": {
        "title": "Actions & Connects",
        "blurb": "Publishers, commenters, tool bridges, research, files, "
                 "voice calls, tunnels — the hands of the pride.",
    },
    "observability": {
        "title": "Observability",
        "blurb": "Diagnostics, the LLM station, sigil ecosystem views — "
                 "watching the ship and its providers.",
    },
    "composition": {
        "title": "Composition",
        "blurb": "Task composer, broadcast, eval harness — shaping work "
                 "before it runs.",
    },
    "registry": {
        "title": "Registry & Ecosystem",
        "blurb": "Forge, hub / federation, Ways — the ecosystem shelves.",
    },
    "other": {
        "title": "Other / Utility",
        "blurb": "Everything that does not fit a shelf above.",
    },
}

CATEGORY_ORDER: tuple[str, ...] = tuple(CATEGORY_LABELS)

# ----------------------------------------------------------- system shelf
# The TZ shelf (security-audit, tarelgo-logs, resource-limiter,
# prompt-injection-guard, dlp-redaction, permission-guard, null1-core,
# temple, temple-issuer-client, sso-gate, audit-rotator) intersected with
# the real fleet: `permission-guard` = tool-call-policy-enforcer,
# `audit-rotator` lives inside tarelgo-logs, `temple-issuer-client` is the
# temple-issuer service (not a plugin). Completed with the rest of the
# security wave that ships default_on: true — the guards the fleet turns
# on by itself.
SYSTEM_PLUGINS: frozenset[str] = frozenset({
    # flight recorders and guards (TZ list, real names)
    "security-audit",
    "tarelgo-logs",
    "resource-limiter",
    "prompt-injection-guard",
    "dlp-redaction",
    "tool-call-policy-enforcer",       # the permission guard of the fleet
    "memory-guard",
    "session-isolation-guard",
    "behavioral-anomaly-detector",
    "compliance-evidence-chain",
    "security-regression-runner",
    "plugin-supply-chain-guard",
    "multimodal-preprocessor",
    # identity core (TZ list)
    "null1-core",
    "temple",
    "sso-gate",
})

# ------------------------------------------------------------- category map
# Every shipped plugin exactly once. Names are the folder / manifest names
# of the 80-plugin pack (tarelgo-aia-plugins, synced into the core repo).
CATEGORY_MAP: dict[str, str] = {
    # ---- system (see SYSTEM_PLUGINS; listed here too so the map is total)
    "security-audit": "system",
    "tarelgo-logs": "system",
    "resource-limiter": "system",
    "prompt-injection-guard": "system",
    "dlp-redaction": "system",
    "tool-call-policy-enforcer": "system",
    "memory-guard": "system",
    "session-isolation-guard": "system",
    "behavioral-anomaly-detector": "system",
    "compliance-evidence-chain": "system",
    "security-regression-runner": "system",
    "plugin-supply-chain-guard": "system",
    "multimodal-preprocessor": "system",
    "null1-core": "system",
    "temple": "system",
    "sso-gate": "system",

    # ---- channels & HITL
    "telegram-approval": "channel",
    "telegram-comments": "channel",
    "telegram-link": "channel",
    "telegram-publisher": "channel",
    "discord-approval": "channel",
    "discord-comments": "channel",
    "discord-publisher": "channel",
    "slack-adapter": "channel",
    "email-link": "channel",
    "whatsapp-adapter": "channel",
    "max-adapter": "channel",
    "wechat-adapter": "channel",
    "notify-hub": "channel",
    "webhook-hub": "channel",
    "mobile-bridge": "channel",
    "discourse-bridge": "channel",

    # ---- actions & connects
    "bluesky-publisher": "action",
    "devto-publisher": "action",
    "ghost-publisher": "action",
    "hashnode-publisher": "action",
    "linkedin-publisher": "action",
    "mastodon-publisher": "action",
    "medium-publisher": "action",
    "reddit-publisher": "action",
    "vk-publisher": "action",
    "wordpress-publisher": "action",
    "x-publisher": "action",
    "reddit-commenter": "action",
    "x-commenter": "action",
    "web-eye": "action",
    "pride-call": "action",
    "courier": "action",
    "scribe": "action",
    "atlas": "action",
    "rss-reader": "action",
    "searxng-search": "action",
    "github-bridge": "action",
    "tarelgo-github": "action",
    "page-watch": "action",
    "hashtag-tracker": "action",
    "brand-mention-listener": "action",
    "discourse-lead-tracker": "action",
    "files-io": "action",
    "utm-link-builder": "action",
    "feedback-loop": "action",
    "oauth-token-manager": "action",
    "mcp-bridge": "action",
    "service-onboarder": "action",
    "tunnel-keeper": "action",
    "text-guard": "action",

    # ---- observability
    "diagnostics-dashboard": "observability",
    "diagnostics-station": "observability",
    "null1-nexus": "observability",
    "sigil-directory": "observability",
    "sigil-reputation": "observability",
    "tarelgo-desk": "observability",
    "net-doctor": "observability",

    # ---- composition
    "task-composer": "composition",
    "broadcast": "composition",
    "eval-runner": "composition",

    # ---- registry & ecosystem
    "plugin-forge": "registry",
    "ways-pro": "registry",
    "tarelgo-hub": "registry",

    # ---- other / utility
    "example-hello": "other",
}


def catalog_for(name: str) -> dict:
    """Deck metadata for one plugin: shelf key, display title and whether
    it belongs to the locked system shelf. Never raises — an unknown name
    falls back to `other` / non-system, so a fresh pack always renders.
    SYSTEM_PLUGINS always wins over the map: the invariant `system name =>
    system shelf` cannot drift with a map typo."""
    if name in SYSTEM_PLUGINS:
        key = "system"
    else:
        key = CATEGORY_MAP.get(name, "other")
        if key not in CATEGORY_LABELS:  # defensive: a typo can never break the deck
            key = "other"
    return {
        "key": key,
        "title": CATEGORY_LABELS[key]["title"],
        "blurb": CATEGORY_LABELS[key]["blurb"],
        "is_system": key == "system",
    }
