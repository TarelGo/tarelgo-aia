# Changelog

All notable changes to **TarelGo AIA** are documented in this file.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project aims to follow [Semantic Versioning](https://semver.org/).

## [1.3.10-pack] — tunnel-keeper + the Windows 10 offline bundle

The **bundled pack** (`plugins/`) is refreshed with **tunnel-keeper 1.0.0**
from [tarelgo-aia-plugins](https://github.com/tarelgo-aia-plugins)
**v1.3.10**: the SSH port forwarding supervisor — the domain-free way to
reach admin panels that live on plain ports (Nest 1.1 port mode 8001-8099,
Temple Issuer 9100, a second AIA instance). A supervisor daemon thread
inside the kernel process is the ONLY owner of ssh children; trees and the
stdlib sidecar panel (`tunnel_board.py`) feed it through one shared SQLite
ops deck; every value that reaches an ssh argv passes strict fullmatch
gates (the Nest 1.1 argv-barrier discipline); ssh runs as an argv LIST with
`BatchMode=yes` + `ExitOnForwardFailure=yes` (key auth only, no passwords
in the deck, a failed bind is a failed tunnel); remote ends are
loopback-only until `allow_remote_any=1`; auto_up tunnels restart with
backoff up to `max_restarts`; surviving ssh children are adopted by pid
after a hard kernel restart; every forwarded port is TCP-verified; every
transition is journaled and emitted (`custom.tunnel.*`). Twelve `tunnel_*`
actions, snapshot export/import, a dark single-page sidecar panel on
127.0.0.1 with one-click open links
(`http://127.0.0.1:8001/<panel-path>/`). Ships disabled — enable it on the
Plugins page. Catalog drift-guard story stays ONE truth:
**README + PLUGINS.md == 80 manifests on disk**. The kernel itself is NOT
touched (stays **1.3.3**).

## [1.3.9-pack] — the composition wave merge (bundled pack + Nest argv gate)

The **bundled pack** (`plugins/`) is refreshed from
[tarelgo-aia-plugins](https://github.com/TarelGo/tarelgo-aia-plugins)
**v1.3.9**: six new opt-in plugins (slack-adapter, broadcast,
feedback-loop, oauth-token-manager, eval-runner, mobile-bridge) plus
the earlier null1-nexus that the bundled copy was still missing —
the catalog drift-guard story stays ONE truth:
**README + PLUGINS.md == 79 manifests on disk**. The kernel itself is
NOT touched (stays **1.3.3**).

- **Pack hygiene** lands with the merge: `gh_search` → `gh_code_search`
  in tarelgo-github 1.0.1 (github-bridge owns `gh_search`; the two
  plugins could never be enabled together before), tarelgo-desk 1.0.1
  declares its three `custom.*` events, and the five bridge plugins
  move to 1.0.2 with plugin-namespaced secret keys
  (`courier_gmail_token`, `github_bridge_token`, `pridecall_openai_key`,
  `scribe_*`, `webeye_*`) — rename each secret once after pulling.
- **Nest — the Critical CodeQL finding closed**
  (`py/command-line-injection`, CWE-78/88, `nest/nest/instances.py`):
  every string reaching a subprocess argv passes an explicit gate
  first — a hard systemctl-verb whitelist and strict `re.fullmatch`
  gates for slug, unit prefix, the composed unit name, the `ws_<slug>`
  OS user and the venv/pip paths (`_gate_unit()` is the single choke
  point; `assert`s replaced by hard gates). On top: `op()` / `status()`
  / `delete()` rebind the slug to the canonical DB row value (the
  request string is only the lookup key), the invite page escapes
  every interpolated value (`py/reflective-xss`), the six
  exception-into-response handlers return stable public messages with
  the detail in the audit journal (`py/stack-trace-exposure` ×6), and
  the backup restore hands the CHECKED member list to the extractor
  (`py/tarslip`). The whole `nest/` tree is at **0 findings** on the
  extended CodeQL security suite — in BOTH repos.
- **null1-nexus — the QR-payload bug (found by the battery, 12% of
  codes)**: the mod-37 check alphabet has 5 URL-hostile symbols
  (`*~$=U`) and ~12% of minted NXS/NXA codes carried one — the scanned
  QR payload lost its check character and `nexus_access` refused.
  `_code_new` rerolls until the check character is URL-safe; the
  payload parser percent-decodes and accepts the full check alphabet.
- **memory-guard**: the misnamed `secret` history key (it held only
  the masked SHAPE) renamed to `secret_shape` — the name was itself
  the CodeQL `py/clear-text-storage-sensitive-data` trigger.
- **Docs**: PLUGINS.md gets the Cross-publishing & feedback and
  Credentials & quality sections; the catalog counts move 72 → 79
  everywhere (README docs map, panel screenshots captions,
  MAINTAINERS.md).

## [1.3.3] — the sandbox wave (per-NULL1 budgets + graceful degradation)

Kernel **1.3.2 → 1.3.3** — additive only, no breaking change: in-process
plugins load exactly as before. No new plugins: everything extends the
existing PluginManager, null1-core, resource-limiter, tarelgo-hub,
tests/CI and the docs.

### Added — kernel

- **Plugin subprocess sandbox** (`aia/plugins/sandbox.py`,
  `aia/plugins/sandbox_host.py`, PluginManager): a manifest with
  `sandbox: true` runs the plugin in its OWN Python process — JSON-RPC
  over stdin/stdout, `on_load` / `on_action` / `on_error` / `on_unload`
  over IPC with per-call wall-clock kill, hard memory ceiling
  (`RLIMIT_AS`, 256 MB default) and a per-call CPU budget; a child-side
  audit-hook jail (fs to the plugin data dir, no raw sockets, no
  process spawn, no `import aia`); secrets travel ONLY per-key over IPC
  against the declared list (child env carries no kernel env, no .env —
  keys never in `/proc/<pid>/environ`). Kill / breach -> plugin
  `degraded` + `custom.sandbox.*` audit events. Fail-closed: with
  `AIA_PLUGIN_SANDBOX=0` a `sandbox: true` plugin REFUSES to load —
  never a silent in-process fallback. (TZ item 1)
- **Federation graceful degradation** (`aia/hub_client.py`,
  `aia/federation.py`, panel): the client cache of discovery /
  certificate material (TTL `TARELGO_FED_CACHE_TTL`, default 600 s);
  the hub down = work on the cache with an honest `stale` mark +
  "last verified HH:MM"; `federation.stale` / `federation.unavailable` /
  `federation.revoked` kernel events; the panel indicator
  **Federation: fresh / stale / unavailable**; `TARELGO_HUB_TRANSPORT=relay`
  falls back to `direct` with ONE warning (dead flag, no silent 501);
  the revocation window is documented (~7 min worst case). (TZ item 3)

### Added — plugins (no new plugins, extensions only)

- **null1-core 1.1**: per-NULL1 budgets — usage aggregated per sigil
  from the bus (tokens, cost by `provider_prices`, tool/hitl counters),
  limits per NULL1 (override -> class default -> off), soft (alert per
  period) / hard (deny in the atomic `budget_snapshot.json`) /
  off, six new actions (`null1_limit_set/get/check`, `null1_usage`,
  `null1_report`, `null1_top`), `custom.null1.limit_exceeded` /
  `custom.null1.budget_reset`. (TZ item 2)
- **resource-limiter 1.1**: the enforcement arm of the hard budgets —
  blocks the next llm/tool call of an exhausted entity with
  `denied_by_null1_budget` (fail-closed even in flag mode; the human
  gate stays reachable). (TZ item 2)
- **security-audit 1.3**: journals the sandbox, budget and federation
  event families. (TZ items 1-3 audit)
- **tarelgo-hub 1.2.1**: the `hub_health` Action Tree node (fresh /
  stale / unavailable + last verified HH:MM). (TZ item 3)

### Added — tests / CI / docs

- `tests/test_sandbox_v133.py` (41 checks), `tests/test_null1_budget_v133.py`
  (34), `tests/test_federation_v133_graceful.py` (21). (TZ items 1-3)
- **Real-Discourse integration**: `docker-compose.test.yml` +
  `tests/test_temple_integration_discourse.py` — the full temple cycle
  (put -> post in the Temple category -> recall from Discourse ->
  forget -> snapshot -> reincarnate on a clean instance), write-behind
  pending/delivery, checksums, NULL1 on board, no secrets in the
  journal; `.github/workflows/ci.yml` (the integration job
  continue-on-error). (TZ item 4)
- **Bus factor**: `.github/CODEOWNERS` mapped per category with the
  co-maintainer ladder; CONTRIBUTING "Maintainers" rewritten
  (criteria: N accepted PRs + kernel knowledge; rights ladder:
  write on plugins/, review on PRs, core after probation);
  `docs/MAINTAINERS.md` with the ready-to-post
  "Find a co-maintainer for core" issue (help wanted). (TZ item 5)


## [Unreleased] — the bundled pack sync (tarelgo-aia-plugins v1.3.6)

The **bundled plugins** are synced from
[tarelgo-aia-plugins](https://github.com/TarelGo/tarelgo-aia-plugins)
at the **Nest wave v1.3.6**. The kernel stays **v1.3.2** — only two
additive, behavior-preserving changes landed in `aia/` (below), plus the
new services that live NEXT to the core.

### Added — core (additive, off by default)

- **Local LLM provider first in the OR-chain** (`aia/config.py`,
  `aia/engine/providers.py`, `.env.example`, Settings page): set
  `LOCAL_LLM_BASE_URL` (+ `LOCAL_LLM_MODEL`) and a local Ollama /
  llama.cpp / vLLM / LM Studio server joins the chain FIRST with no API
  key. Unset — the entry is skipped and the chain behaves byte-for-byte
  like v1.3.2. An instance without cloud keys can now run Patrols fully
  offline.
- **Nest + Temple Issuer services** ship in-tree: `nest/` (the TarelGo
  Nest control plane 1.1 — up to 5 instances, invites+QR, SSO JWT,
  limits, audit, backups, and **port mode: every admin panel on its own
  port of one local IP, no domains needed — built for SSH tunnels**) and
  `temple-issuer/` (the unified NULL1 registry). The core code is not
  touched by either; deploy units live in `deploy/`.

### Changed — bundled plugins (synced from the pack)

- temple **3.2.0** (issuer_mode remote), tarelgo-logs **1.3.0** (FTS5
  search + log_gc), security-audit **1.2.1**, net-doctor **1.1.0**
  (llm_ping pings the LOCAL server first), **new** `null1-core` 1.0,
  `sso-gate` 1.0, diagnostics-station, sso-gate's Nest integration.
- **Six plugins un-broken**: atlas, courier, github-bridge, pride-call,
  scribe, web-eye declared secret keys in UPPERCASE, which the kernel's
  strict manifest parser refuses — the plugins could never load. Secret
  keys are now lowercase (`github_token`, `courier_bridge_token`, …),
  versions 1.0.0 → 1.0.1. If you had stored values under the old names,
  re-enter them on the Plugins page.
- The catalog drift-guard now passes: README + PLUGINS.md state **72**
  bundled plugins and list every manifest.

### Docs

- README: pet-case GIF, the seven-word glossary, the Nest wave section,
  the offline (Ollama) note, "powers Pro" wording removed (the only
  Pro-tier kernel hook is `provider_select`, now also stated in
  OPEN_CORE.md).
- New: TRAIL_LIBRARY.md (6 one-command Trails, pet case first),
  templates/ + scripts/template-install.py, ROADMAP.md (feature freeze
  until 20 live users), .github/CODEOWNERS, CONTRIBUTING Maintainers,
  SECURITY.md in-process honesty, federation revocation-window note.

## [1.3.2] — 2026-12-19

### Added — Temple v2.0.0: the driver wave + primary memory & rebirth

The Temple of memory becomes the Temple of memory AND reincarnation. The
storage backend is now the user's choice, the agent's primary memory is an
inviolable, checksummed, TGID-stamped vault, and every life is restartable —
including the whole AIKI pride in one approved call.

- **ONE dumb four-op carrier contract** (put / scan / forget / ping) with
  THREE interchangeable backends behind the new `driver` config:
  **sqlite** (default — private FTS5 file `temple.db`, zero external
  dependencies), **discourse** (the v1.x legacy carrier — BEHAVIOR
  PRESERVED: same topics, same payload envelope, same privacy modes, same
  DLP/HITL/limits; existing users keep it until they migrate) and
  **remote** (any REST endpoint per `plugins/temple/TEMPLE_REMOTE_API.md`,
  Bearer token, fail-closed: no token → the carrier refuses to start; a
  timeout is a loud "memory backend unreachable"; a 401 is never retried
  silently). A new carrier = four functions with fixed signatures in the
  CARRIERS registry.
- **Ranking lives in the plugin**, not the carrier: candidates are scored
  with ONE shared blend (0.65·text-match + 0.35·recency) and cut to top-K —
  the same data recalls in the same order on sqlite, discourse and remote
  (proven by the conformance suite's parity test).
- **Primary memory & rebirth**: `temple_snapshot` freezes an agent's
  current memory into the inviolable vault — every fragment copied with
  `immutable: true` (the Vow) plus one checksummed manifest carrying the
  set-checksum and the node TGID (`tga_…`); the first snapshot of an agent
  becomes its PRIMARY automatically. `temple_reincarnate` resets the agent
  to that saved state — the current life is ARCHIVED under renamed keys
  (`…:inc1`, never silently destroyed), the saved fragments are replayed
  with fresh versions and `reincarnated:` provenance, the incarnation
  counter grows into the lineage. Double confirmation (`confirm:
  "REINCARNATE"`) + the plugin's blocking HITL; silence = REJECT.
  `all_aiki: true` resets every AIKI of the pride under an AIA leader in
  ONE approved call — each to ITS OWN primary snapshot.
- **The rituals** (all plugin-side, never in the carrier): the **Vow**
  (immutable fragments refuse forget/pyre/amend until the unbind ritual —
  confirm `UNBIND` + HITL), the **Pyre** (`temple_pyre` — secure erase:
  carrier delete + index delete + sqlite VACUUM; confirm `PYRE` + HITL),
  **Repentance** (`temple_amend` — version bump, previous checksum into
  the Chronicle), the **Chronicle** (`temple_history` — append-only JSONL,
  survives carrier switches), **Confession** (`temple_confess` — a
  human-readable "what do I remember"), **Invocation** (`temple_recall` —
  ranked top-K with kind/tags/confidence filters), the **Wanderer**
  (`temple_put {ttl_seconds}` — ephemeral memory, patrol sweeps it),
  **Vigil** (`temple_vigil` — staleness/expiry watchlist), **Offering**
  (`temple_gift` — cross-agent copy, still behind
  `allow_cross_agent_write`), **Lineage** (`temple_lineage`),
  **Patrol** (`temple_patrol` — scheduler housekeeping).
- **No new entities**: agents are addressed by their REAL kernel ids;
  fragments, snapshots, gifts and lineage records carry the node TGID;
  destructive rituals create REAL kernel approvals.
- **On-the-fly carrier switching is forbidden** while the current carrier
  holds memory — `temple_migrate` is the only door (payload envelopes travel
  byte-identical; `purge:true` wipes the source; a partial failure aborts
  the whole migration fail-closed).
- **Standalone-ready by construction**: the carrier contract is documented
  in `plugins/temple/TEMPLE_REMOTE_API.md` (v1 spec with curl examples and
  error codes); `examples/temple_remote_ref.py` is a ~100-line stdlib
  reference server; `temple_client.py` is a dependency-free client for
  external agents. Splitting Temple out as a standalone memory server is a
  packaging step, not a sprint.
- **Conformance**: `plugins/temple/tests/test_temple.py` (31 checks — the
  legacy surface stays byte-compatible) and
  `plugins/temple/tests/test_temple_v2.py` (16 checks — carrier
  conformance for sqlite and remote, the fail-closed ladder, ranking
  parity, migration + the switch guard, the whole rebirth ritual, the
  Vow/Pyre/Repentance gates, Wanderer/Vigil/Offering/Lineage/Confession).
- **New Trail example** `examples/temple-primary-reset.json` — the
  primary-memory reset ritual as a ready action tree.
- README of the plugin rewritten for the v2 model (carrier table, the
  rebirth flow, the rituals map).

### Changed — the fail-closed wave lands in the bundled pack

The security wave merged into [TarelGo/tarelgo-aia-plugins](https://github.com/TarelGo/tarelgo-aia-plugins)
as `v1.3.1-security1` (PR #1) is now also bundled with the core, so the
main repository and the plugin pack ship the same code again. Plugins and
configs only — the kernel is untouched.

- **email-link 1.0.0 → 1.1.0** — the HITL verdict is bound to a one-time
  code delivered only inside the approval request mail. A forged
  `From:` replying `approve 12` without the code is a silent refusal
  that still lands in the security-audit journal; wrong / expired /
  replayed codes refuse; codes burn after success and are masked in
  logs; MTA `Authentication-Results` (spf/dmarc/arc = fail) block
  outright, an absent header is marked but does not block.
- **webhook-hub 1.0.0 → 1.1.0** — **breaking:** HMAC verification is
  REQUIRED by default (`verify_hmac: required`,
  `TARELGO_WEBHOOK_HMAC_REQUIRED=true`). A hook without a secret is
  refused; a bad or missing signature is refused; every refusal is
  audited. `optional` is an explicit per-hook decision that re-reports
  itself loudly at every startup.
- **compliance-evidence-chain 1.0.0 → 1.1.0** — the hash-chained journal
  rotates at `TARELGO_AUDIT_MAX_MB` (default 100 MB) into the fs-jailed
  `archive/`, the chain continues across the rotation through an
  explicit `audit.rotation` marker; `evidence_size` feeds the weekly
  patrol. Archives never deleted by default.
- **security-audit 1.0.0 → 1.1.0** — archive-based rotation (never
  delete by default) and subscriptions to the wave's refusal events.
- **tarelgo-logs 1.2.0 → 1.2.1** — displaced rotations archived, not
  deleted.
- **net-doctor 1.0.0 → 1.0.1** — new `disk_check` action (and a disk
  line in `net_report`): warns below 10% / 500 MB free, shouts
  `custom.disk.low`.
- **telegram-link 1.1.0 → 1.1.1 / discord-approval 1.1.0 → 1.1.1** —
  every refused command from a non-allowlisted user also lands in the
  security-audit journal.
- **New `deploy/logrotate-tarelgo-aia.conf`** — the OS-level logrotate
  config for the service log file (archive + compress + `copytruncate`,
  30 rotations / 60 days, never deleted outright). The kernel's own
  `audit_log` is a SQLite table (never auto-deleted) and plugin JSONL
  journals rotate themselves since security1 — this config covers the
  remaining file, the service log.
- **SECURITY.md** now states the honest posture: no independent security
  audits yet (reports welcome), aligned with the OWASP Agentic Top 10
  (self-assessed), no regulator-grade claims.
- **PLUGINS.md** catalog rows for the wave plugins refreshed
  (`webhook-hub`: HMAC required by default; `compliance-evidence-chain`:
  tamper-evident, not "regulator-grade"; archive rotation mentioned).

## [1.3.1] — 2026-12-19

### Fixed — the push-prep wave (found by the full-suite run + live plugin drill)

- **The Command Deck is back.** The v1.0.0 deck markup never made it into the
  repo: `dashboard.html` shipped the old v0.4.2 stats grid while
  `routes_ops.py` carried the whole deck backend (tier-1 context, the
  `/partials/dash/<section>` lazy door and the full CSS). The template now
  renders the real COMMAND DECK: the deck-head flags (PRIDE ON/STOPPED, SCHED,
  PLUGINS, SQUADS PAUSED), the tier-1 tiles (PRIDE, AIKI HUNTERS, NEURO BRAINS,
  RUNS · 24H with the ok-rate bar, HITL QUEUE with `tile-alert`, TOKENS · 7D)
  and six lazy HTMX tiles (ORDER TO AIA, RECENT RUNS, PLUGIN FLEET,
  NEXT WINDOWS, EVENT BELL, SYSTEM READOUT). `test_local_v100` ALL GREEN.
- **`aia/identity.py` lost its v1.1.0 public API in the 1.2.0 merge** —
  `is_uuid()` and `obj_hash()` are restored and `canonical_json()` again uses
  `surrogatepass` (byte-identical for every well-formed string; unpaired
  surrogates stay stable instead of raising). The R1 acceptance suite runs again.
- **`deploy-my.sh --force` could eat runtime data.** `git stash push -u` had no
  pathspec, so untracked `backups/` and even `data/` (the live SQLite DB) were
  swallowed into the auto-stash and never popped — the node would boot with an
  empty data dir. The stash now uses the same exclusions the dirty check uses.
  Also `deploy-my.sh` / `install.sh` are executable again (644 -> 755): after
  unpacking the archive `./install.sh` works.
- **PLUGINS.md catalog drift.** Rows added for `diagnostics-station` and
  `temple` (61 rows == 61 manifests); the stale "available in 2.0" wording of
  the `tarelgo-hub` / `ways-pro` rows refreshed; README counts 59 -> 61.
- **Era-chain regression harnesses.** The whitelists of v061/v071/v072/v092/
  v093 now recognize the Plugin-API 2.2 pin and the manifest-count pins, and
  each harness wipes its stale `/tmp/aia-vXXX-regress` dir before the
  subprocess run (the era results stop flip-flopping).
- **Test maintenance.** `test_federation_110` gained an explicit era gate
  (sections B..J are the v1.1.0 record; the era-independent core — ID model +
  canonical hashing — runs on every build). `test_local_v042` drives the
  v0.8.0 conversation guard off through its own documented parameter
  (`pride_cooldown_min=0`) so the v0.4.2 propose/dedup flows are observable
  again. `test_local_v044` reads a 6-line tail (tarelgo-logs v1.2 bus capture
  interleaves kernel events into the stream). v094 got the
  "Deploy on a VPS — one line" README section it always asserted.

Full validation on this build: **32/32 test suites PASS** (14 outright + 18
era suites passing on their pins with all internal regression harnesses green),
**61/61 bundled plugins live-drilled** (enable -> real dispatch through the
kernel hook chain, 0 crashes, 0 enable failures), security fleet **10/10**
(`sec_regress` against the live chains), federation join/heartbeat/leave and
Ways OAuth 2.1 + PKCE demos green.

## [1.3.0] — 2026-12-19

### Added — Ways Hub: external participants (tgw_) are ON

The Federation can now host EXTERNAL members — external orchestrators of LLM,
external providers and agents (TGF v2.5 §7-§8). One release, four things that
really work:

- **tgw_ by invitation only.** The steward (the program owner) issues a
  one-shot invitation in the panel (that click IS the HITL consent) or via
  the `ways_invite` action; kinds `external_client` / `external_provider` /
  `external_agent` (P3-16). The invitation is claimed exactly once and
  expires; the plaintext token is shown ONCE and never stored (sha256 at
  rest). Redeeming issues the `tgw_` + the first API key; providers/agents
  join the hosted federation as external members with a certificate.
- **Two credential families.** API keys: `kid` + `jkt`, TTL, rotation with a
  grace window — a SUPERSEDED key used after the window revokes the whole
  grant (reuse detection). OAuth 2.1 + PKCE: S256 only (plain refused),
  code_verifier 43-128, code TTL <= 10 min, one-shot, redirect_uri EXACT
  match; refresh tokens rotate on every use — presenting a rotated one
  revokes the WHOLE family (and the family id persists across the chain).
- **The sandbox door.** `POST /ways/v1/door` — a fixed, read-only allowlist
  (`status`, `federation.info`, `federation.members` masked,
  `discovery.read`); no fs, no network, no task submission, no plugin exec
  is reachable by a tgw_. Scopes (`federation:read`, `status:read`,
  `events:read`) gate every action. Every call lands in the ledger with
  `via: direct | gate_ai_proxy` (§8; anything else -> refused).
- **Quotas + revocation.** Per-tgw_ daily cap (persistent `quotas` table) +
  token bucket (60/min, burst 20), both fail-closed. Revocation
  (steward/Architector) is a kill-switch: client + keys + token families +
  federation membership die at once, a `revocations` row and a ledger
  record are written. Public verify-URL `/ways/v1/verify/{tgw}`.
- **Discovery.** `/.well-known/tarelgo-ways.json` — opt-in: all ways doors
  answer `503 ways_closed` unless `TARELGO_FEDERATION_MODE=core` AND
  `TARELGO_WAYS_HUB_ENABLED=1` (preview keeps its "no network doors"
  promise).
- **Panel.** The Federation page grows a **Ways Hub** card: doors state,
  invite form (kind/redirect/scopes), pending invitations, client table
  with usage + rotate + revoke, one-time secret view (self-destructs).
- **Plugin** `ways-pro` v1.3.0 (installed, DISABLED — enable on the Plugins
  page): `ways_status`, `ways_invite`, `ways_clients`, `ways_revoke`,
  `ways_ledger`, `ways_test`. provider_select stays silent until routes are
  configured (the LLM router part is dormant by design).
- **Tests:** `tests/test_ways_v130_unit.py` (62 checks: invitation
  lifecycle, kid/jkt/rotation/reuse, PKCE S256 discipline, quotas,
  revocation, via, allowlist), `tests/test_ways_v130_e2e.py` (24 checks,
  real HTTP: discovery, redeem, full OAuth flow, refresh-reuse, API-key
  flow, quotas, revocation, verify-URL, external membership), and
  `tests/test_plugins_v130.py` (ways-pro: disabled by default, enable ->
  actions answer).

### Changed
- VERSION 1.2.0 -> 1.3.0; the R1-era refusal of `TARELGO_WAYS_HUB_ENABLED=1`
  is retired (that config is now the opt-in flag); the R1 placeholder
  tables (`pkce_sessions`, `quotas`, `revocations`) now carry live data.

## [1.2.0] — 2026-12-18

### Added — Federation Core + TarelGo Hub: the network slice is ON

The 1.1.0 data layer (IDs, draft federation, certificates, ledger) now talks.
One release, three things that really work:

- **Hub network.** Any aia-service copy anywhere on the internet can host a
  federation (`TARELGO_FEDERATION_MODE=core`): the public doors
  `/.well-known/tarelgo-hub.json` + `/hub/v1/*` — join handshake
  (hello -> challenge -> proof -> accept), signed heartbeat/leave envelopes
  (Ed25519 over canonical JSON; replay protection: max age + clock skew +
  persistent per-peer nonce cache), versioned discovery with ETag, member
  docs, public verify-URLs, token-bucket rate limits (fail-closed), clone
  detection (409 clone_conflict + ledger record), `mesh` -> 501.
- **Federation rights.** CREATE = the program owner only (the panel session
  IS the owner; the founder's tga_ becomes federation_core_tga forever; the
  name may be renamed exactly ONCE). JOIN = any other owner (the panel
  button, or headless `TARELGO_HUB_JOIN_URL` at startup): the certificate is
  verified against the core key the hub itself published BEFORE it is
  stored, a signed heartbeat keeps the membership alive every 60 s,
  discovery polls at most every 30 s, leaving is a kill-switch that always
  works — locally even when the hub is unreachable.
- **Identity v2.** `identity.json` schema_version 2 (migrated in place, IDs
  preserved); the Architector ID reset = creator.key signature over a
  one-shot challenge + `TARELGO_CREATOR_UID` + the literal confirm phrase,
  loopback-only, encrypted backup taken first; creator enrollment stores
  only the public-key fingerprint.
- **Plugins** (installed, DISABLED by default — enable on the Plugins page):
  `tarelgo-hub` (hub_status, hub_federation_info, hub_members,
  hub_discovery_refresh, hub_heartbeat) and `diagnostics-station`
  (the Station/Radar address book of LLM providers with economical pings:
  min interval, daily fuse, TTL cache, 429 backoff, stop-crank, export
  without secrets).
- **Tests:** `tests/test_federation_v120_unit.py` (70 checks),
  `tests/test_federation_v120_e2e.py` (29 checks, TWO REAL nodes over HTTP),
  `tests/test_plugins_v120.py` (40 checks), `scripts/demo_federation.py`
  (a live 2-node demo). The draft-era `tests/test_federation_110.py` is
  superseded and removed.

### Fixed (found by the merge acceptance run)
- **Hub doors are now really closed outside core mode.** The read doors
  (`/.well-known/tarelgo-hub.json`, `/hub/v1/discovery.json`,
  `/hub/v1/members/{tga}.json`, `/hub/v1/verify/{tga}`) answered 200 in
  preview/off mode, leaking the node's keys and endpoints — the promised
  mode table says preview = data only, NO network doors. Every public door
  (read AND write) now answers `503 hub_closed` while
  `TARELGO_FEDERATION_MODE != core` (or `TARELGO_HUB_ENABLED=0`),
  fail-closed, nothing leaks.
- **The federation plugins can actually be enabled.** The 1.1.0 draft-era
  blocklist (`FEDERATION_CORE_PLUGINS` in `enable()` + `load()`) refused
  `tarelgo-hub` with "available in 2.0" — but 1.2.0 IS the Federation Core
  kernel. The gate is retired; the plugins still ship disabled
  (`default_on: false`) and the owner enables them on the Plugins page.
- **diagnostics-station manifest matches kernel policy.** The kernel
  action-name rule (`^[a-z][a-z0-9_]{1,39}$`) rejects dotted names, so the
  manifest could not even parse; the 14 actions are renamed
  `station.*` -> `station_*` (manifest, plugin help text, README).

### Changed
- `aia/identity.py`, `aia/federation.py`, `aia/web/routes_federation.py`
  replaced by the 1.2.0 cores (a superset: the 1.1.0 entry points —
  `identity.ensure()/view()`, `federation.ensure()/view()/create_draft()/
  leave()`, the draft-era panel forms and the loopback JSON door — keep
  working through a documented compatibility layer).
- VERSION 1.1.0 -> 1.2.0; `TARELGO_FEDERATION_MODE` default `off` ->
  `preview` (data only, no doors; `core` opens the Hub network).
- The dashboard Federation block and the Settings Identity block keep their
  1.1.0 layout and now render live 1.2.0 data; a **Federation** nav item
  opens the full admin page (create / rename-once / join / leave /
  certificate / identity backup).

## [1.1.0] — 2026-12-18

### Added — TarelGo Federation Infrastructure (TGF) R1: IDs + federation core (data, no network)

The federation lands as DATA first (TGF spec v2.5, R1). Nothing dials out:
IDs, the draft federation, certificates, the ledger and the UI exist; the
network turns on with the AIA 2.0.0 Federation Core.

**Identity — generated once, forever.** `tga_` / `tgf_` (`tga_` + 8 base32)
and `instance_id` (UUID v4) are generated locally at first start and live in
`data/identity.json` (`schema_version: 1`, encrypted backups, refuse-to-start
on a newer schema). `instance_id_hash = base64url(SHA-256(ASCII(UUID)))`;
`certificate_hash = base64url(SHA-256(canonical_json(cert)))` — canonical JSON:
sorted keys, no whitespace, UTF-8. Keys, four purposes (P4-1):
`node.key` (Ed25519, 0600), `approval.key` (Ed25519, server-side, losing it
degrades instead of blocking — P3-14), `backup.key` (AES-256-GCM over
identity backups), `creator.key` — OFFLINE with the Creator; only the
fingerprint of its public half is pinned (TARELGO_CREATOR_PUBKEY/_FILE).

**Architector = the Creator of this AIA.** Changing or deleting IDs is the
exclusive procedure: creator.key signature over the reset challenge +
`TARELGO_CREATOR_UID` + the literal confirm phrase ("I understand: this
changes node identity"). Wrong UID / missing key / bad signature ->
PermissionError + audit; wrong phrase -> ValueError + audit. The procedure
backs up, auto-Leaves the federation and mints the NEW identity — recovery
does not exist by design. `POST /identity/reset` is a LOOPBACK-ONLY door
(P4-2): non-loopback clients get a bare 404, auth is creator.key + UID,
never a session or API key. There is NO Reset ID button in the UI. Key
rotation (never the ID) is dual-signature with a 72h coexistence window
(`superseded_by`, TARELGO_KEY_COEXISTENCE_HOURS).

**Federation core data.** `federations` / `federation_members` /
`certificates` / `participants` tables; the unified registry
(`kind: node | external | federation`); `federation_name` generated at draft
creation and renameable ONCE (`federation_rename_locked=true` afterwards);
`federation_core_tga` immutable; the draft carries one core member row and
one self-signed certificate (Ed25519 over canonical JSON, exactly ONE
`is_default` among active — a second one is refused 400 + audit); basic
capability negotiation (intersection, min contract version, empty ->
refused on accept in 2.0). External members (`tgw_`) are refused in 1.1.0.
`TARELGO_FEDERATION_MODE=off|preview|core`: off = Local only; preview = the
federation core data arms; core = the 2.0 kernel — every arm attempt raises
`available in 2.0` (caught at boot: loud error, the node keeps serving).

**Ledger.** `LedgerBackend` interface + SQLite backend: WAL, single-writer
queue (the hash chain is stitched inside the writer — concurrent appends
cannot fork it), SHA-256 chain over canonical JSON, genesis 64 zeros,
tamper detection, per-record retention (TARELGO_LEDGER_RETENTION_DAYS=90),
W3C trace ids, `via: direct | gate_ai_proxy` and the 2.0 placeholders
(`scope`, `goal_id`). Anything but `sqlite` refuses (postgres = R4).

**Transport interfaces, no implementations.** `HubTransport`
(direct/relay constructible stubs, every call refuses), `mesh` ->
`MeshUnavailableError` mapped to HTTP 501, `ExternalDoor`,
`FederationProvider` + `LocalDraftProvider` (local certificates only), and
the 2.0 `Envelope` dataclass preview (canonical serialization, sign/verify).
Placeholders tables for 2.0.0 exist empty (revocations, quotas, nonce_cache,
pkce_sessions) so the 1.1 -> 2.0 migration stays idempotent.

**UI.** The mandatory **Federation Membership** block on the dashboard
(§11.1): Local only / draft states, Core badge + "Federation founder",
role/status/cert line, one-time rename (the button disappears forever after
the first rename), Leave kill-switch, members count. The **Identity** card
in the settings footer (§11.2): tga_/tgf_/masked instance/fingerprint/
approval + creator refs, Backup identity (AES-256-GCM into data/backups).

**Plugins.** `tarelgo-hub` (Federation Hub, R2) and `ways-pro` (Ways Hub
router, R3) ship INSTALLED, DISABLED; enabling is refused with
"available in 2.0" (kernel gate in `enable()` + `load()`, plus the plugins'
own on_load refusal — three independent gates). `provider_select` stays
silent; nothing dials out.

**Env.** The full `TARELGO_*` surface (§12): mode, creator UID/pubkey pin,
key paths, hub/ways flags (Ways Hub enabled in 1.1.0 is a config error),
ledger + replay/revocation/discovery budgets. Invalid values fail fast at
config import.

**Tests.** `tests/test_federation_110.py` — 129 checks, all green: ID model,
keys/backups, the Architector procedure, rotation, federation data rules,
ledger chain soundness/completeness + concurrency, transports/modes, the
plugin gates, the dashboard/settings blocks, the loopback door, and
property/fuzz sweeps (stdlib json, ID uniqueness, corrupt identity.json).

## [0.9.99] — 2026-12-18

### Added — Skills (TarelGo Skill Pack 1.0) + OAuth 2.1 for external agents

The release-candidate kernel opens ONE new surface — skills — and ONE new
inbound door — OAuth 2.1 — with the same threat-fit discipline as the
ingest wave: the kernel never trusts, never executes, and always audits.

**Skills: instructions as data, never code.** A skill is a bundle
(`SKILL.md` front-matter + optional `.md .txt .json .yaml .csv` resources;
executables are REJECTED at install) in the **`tarelgo-skill/1.0` format**:
the `format:` tag in the front-matter is REQUIRED and baked into every
signed manifest, so a TarelGo skill bundle is recognizable by people,
tools and the future skill-sharing infrastructure. The trust pipeline, all
kernel-enforced:

- install: SHA-256 manifest over every file, size/count caps
  (64 KB body, 1 MB bundle, 32 files), copy into `data/skills/<name>/`;
- sign: the instance publishes with its own ed25519 key (auto-generated,
  private half Fernet-encrypted at rest);
- verify: a signature from a publisher key pinned in the admin trust store
  -> `verified`; anything else -> `quarantined` — present in the panel,
  never usable by agents;
- review: the admin accepts-after-reading (`reviewed`) — the HITL gate for
  unsigned packs, logged in the audit log;
- use: the kernel action `skill_use` re-hashes the bundle on EVERY call —
  on-disk drift auto-quarantines the skill instantly and rings the error
  bell; `limits.runs_per_day` is enforced per skill per day;
- panel: the Skills page (import from the `data/skills_inbox` drop zone
  only, review queue, trust store, per-skill counters).

Shipped pack: `skills/tarelgo-aia-remote` — the skill THIS instance shares
with external AI agents so THEY can drive AIA (OAuth login, task
submission, HITL verdicts, skills/events reads).

**OAuth 2.1 (Authorization Code + PKCE, S256 only) for external agents.**
The external agent is a guest, not an admin:

- every grant starts with a human consent INSIDE the hidden panel
  (session + CSRF); an agent can never self-authorize;
- scopes are a fixed catalogue mapped 1:1 to `/api/v1` doors
  (`tasks:submit`, `tasks:read`, `approvals:read`, `approvals:resolve`,
  `skills:read`, `events:read`) — no scope, no door;
- opaque bearer tokens, SHA-256-hashed at rest, 15-minute TTL; refresh
  tokens rotate on every use and a REUSED refresh token revokes the whole
  token family (OAuth 2.1 stolen-token detection);
- RFC 7009 revocation endpoint, client delete/disable kills everything;
- per-client daily caps (tokens/day, API calls/day — Unbounded
  Consumption), IP allowlist applies, every call audited as
  `oauth:<client_id>`;
- new routes: panel `/oauth` (clients, tokens snapshot, consent) and
  public `/api/oauth/token`, `/api/oauth/revoke`, `/api/v1/*` — all with
  opaque errors (the CWE-209 discipline from v0.9.6 applies from day one).

New env flags (brand policy v0.9.99): the flags of NEW, externally visible
subsystems carry the **TARELGO_ prefix** — `TARELGO_SKILLS=0` /
`TARELGO_OAUTH=0` (+ `TARELGO_OAUTH_ACCESS_TTL_MIN`,
`TARELGO_OAUTH_REFRESH_TTL_DAYS`, `TARELGO_OAUTH_TOKENS_PER_DAY`,
`TARELGO_OAUTH_API_CALLS_PER_DAY`) hard-disable / tune each subsystem.
Pre-existing internal flags keep their `AIA_` names for upgrade
compatibility.

Brand visibility on the external surface: every external door stamps
`X-TarelGo-AIA: tarelgo-aia/<version>` on its responses (the `/ingest`
webhook door and the whole `/api/` surface), 401 answers carry the RFC 6750
`WWW-Authenticate: Bearer realm="TarelGo-AIA"` header, `/api/v1/me` and
`/api/v1/skills` announce the skills format (`tarelgo-skill/1.0`) and pack
version, and outbound `http_call` requests identify as
`User-Agent: TarelGo-AIA/<version>`. The brand is visible wherever an
external party talks to — or about — the kernel.

No new dependencies (ed25519 rides the existing `cryptography`), no schema
changes (registry and tokens live in kv), plugins untouched.

New suite: `tests/test_local_v099.py` — 100 checks, ALL GREEN (125 assertions
including the negative branches that only fire when a guard fails to refuse).

### Added — The skill-sharing standard (tarelgo-artifact/1.0) + tarelgo-github plugin

**Skills now TRAVEL.** The distribution standard rides on top of the bundle
format: an exported skill is a single `.tskill` file — a ZIP envelope
declaring `artifact_format: tarelgo-artifact/1.0` that carries the bundle
(`SKILL.md` + resources), the canonical signed manifest, the DETACHED
ed25519 signature and the publisher key, so any other TarelGo AIA instance
can verify it offline and import it:

- export: only a CLEAN bundle travels — every pinned file is re-hashed, a
  drifted or planted bundle refuses to export (loudly, record untouched);
  the artifact is byte-deterministic (fixed ZIP timestamps), so the same
  content always produces the same artifact;
- import: the signature over the manifest is verified against the
  publisher key INSIDE the envelope — tampered content, a broken signature
  or a planted extra file is refused OUTRIGHT, before anything touches the
  disk; trust follows the same pipeline as a folder install (pinned
  publisher key -> `verified`, anything else -> `quarantined` for the
  admin review), and the ORIGINAL signature + key stay in the record so
  the custody chain from the exporter is preserved;
- kernel API: `export_skill` / `inspect_skill_artifact` /
  `import_skill_bytes` / `import_skill_artifact`; artifacts land in
  `data/skills_outbox/`, imports come from the `data/skills_inbox`
  drop zone;
- panel: Export `.tskill` button per skill, "Import a signed artifact"
  card with the inbox `.tskill` candidates;
- OAuth doors: `GET /api/v1/skills/{name}/artifact` (scope `skills:read`,
  same visibility rule as the list door) and `POST /api/v1/skills/import`
  (new scope `skills:install`) — an external agent can distribute skills
  but never grant them trust;
- `/api/v1/me` and `/api/v1/skills` announce `artifact_format`, and the
  shipped remote-skill pack's `endpoints.json` documents both doors.

**`tarelgo-github` 1.0.0 — the pride's GitHub integration.** One host
allowlist (`api.github.com`), a fine-grained PAT in Fernet-encrypted
secrets, and `User-Agent: TarelGo-AIA/<version>` on every call:

- tree actions (16): `gh_repo_get`, `gh_file_read`, `gh_branch_list`,
  `gh_branch_create`, `gh_commit_file` (one-file push with automatic
  current-sha handling — a stale sha fails loudly instead of clobbering),
  `gh_pr_create/list/comment/merge`, `gh_issue_create/list/comment/close`,
  `gh_release_create/list`, `gh_search` (repos/issues/code, `repo:`
  qualifier added automatically);
- signed webhooks IN through `/ingest/tarelgo-github`: the GitHub-native
  HMAC (`x-hub-signature-256`) is verified fail-closed — no
  `webhook_secret` configured means every delivery is refused loudly;
  retries dedupe on the `x-github-delivery` GUID (24 h window); every
  delivery lands in the fs-jail journal;
- handoff into the trail: `issues.opened/reopened`,
  `pull_request.opened/reopened`, `push` and `release.published` become
  REAL kernel tasks via `ctx.tasks_submit` (kernel-owned guards: agent
  active, tree validator, per-plugin daily cap) with `{{gh_event}}
  {{gh_repo}} {{gh_title}} {{gh_url}} {{gh_sender}} {{gh_json}}`
  placeholders injected; with no `default_agent_id` configured, events are
  journalled and logged instead of failing — GitHub never sees a failure
  storm.

### Added — Forge, the visual plugin constructor (plugin-forge 1.0.0)

The Smithy of the Pride: a drag-and-drop canvas (vanilla JS + SVG, zero
dependencies, no CDN, ~8 KB gzip) that turns a block graph into a ready
plugin package — `plugin.yaml`, `main.py` with runnable hook skeletons,
`SKILL.md` in the `tarelgo-skill/1.0` format, smoke tests, LICENSE and a
sha256 `MANIFEST.json` (`tarelgo-plugin-manifest/1.0`). Served by a thin
kernel mount (`routes_forge.py`) under the hidden panel at `/forge` —
session + CSRF enforced by the Guard, graph JSON travels as a form field so
the kernel CSRF contract is untouched; no `/api/*` surface is opened.

Security posture (graphs are DATA): generation only through Jinja2
(SandboxedEnvironment + StrictUndefined), user text crosses into generated
Python as JSON-escaped literals, generated code is never executed
server-side; graph names follow the kernel plugin-name discipline (path
traversal impossible by construction, resolved-prefix re-check as defense in
depth); a reachable `side_effect` action without a `wait_approval` on its
path is a VALIDATION ERROR (auto-HITL, fail-safe reject); cycles without a
condition exit are refused; text fields are screened for prompt-injection
patterns; permissions declared on the graph must cover the nodes' needs;
the plugin writes only inside its fs jail (`forge-out/`), installing into
`plugins/` requires the admin's `allow_install_into_plugins` switch (default
off, never overwrites without Force) and every save/export/install is
audited in the bell. Kill switch: `TARELGO_FORGE=0`.

Action surface: `forge_validate` / `forge_generate` (fs-jailed). The Trail
button exports `tarelgo-trail/1.0` JSON validated against the published
schema of the new [TarelGo Standards](https://github.com/TarelGo/tarelgo-standards)
repository (TRAIL / CONNECT / PROFILE).

New suite: `plugins/plugin-forge/tests/test_plugin_forge.py` — 20 checks,
ALL GREEN (manifest validity, all-template generation, auto-HITL refusal,
path traversal, duplicates, injection refusal, cycle rule, action
round-trip, panel route smoke, cross-repo trail-schema conformance).

### Added — Open standards conformance (TGS-4/5/6) + the discovery door

The kernel now openly speaks the two-wave standards of the new
[TarelGo Standards](https://github.com/TarelGo/tarelgo-standards)
repository: wave 1 data bundles (TGS-1 TRAIL, TGS-2 CONNECT, TGS-3 PROFILE)
and wave 2 trust & doors (TGS-4 Skill Pack `tarelgo-skill/1.0` +
`tarelgo-artifact/1.0`, TGS-5 Agent Door `tarelgo-agent-door/1.0`, TGS-6
Ingest `tarelgo-ingest/1.0`):

- **TGS-5 discovery document:** `GET /.well-known/tarelgo-door.json`
  (public, brand-stamped) — the `tarelgo-agent-door/1.0` document that
  teaches an external agent, in one unauthenticated GET, which doors exist
  and whether the OAuth surface stands (`oauth_enabled`); it advertises the
  public token/revocation endpoints, the scope catalogue, the published
  caps and the out-of-band code URI, and it NEVER leaks the hidden admin
  surface (the consent page stays inside the panel — the human is the
  leader);
- **TGS-4 conformance proven both ways:** the standards repo ships a signed
  `hello-tarelgo-v1.0.0.tskill` example with a published test key, and the
  kernel accepts it through the same `inspect_skill_artifact` /
  `verify_signature` pipeline (cross-repo test vector, reproducible from
  the seed);
- the v099 suite grows to 112 checks, ALL GREEN — including the discovery
  document shape, the no-admin-leak rule and the brand header.

### Added — tarelgo-desk, the agent's coding desk (plugin #57)

The thick plugin an external coding agent (Z.ai — or any TGS-5 OAuth
client) moves INTO, so coding happens inside AIA with all paths preserved:

- **the address book** (`desk_book` op=add/update/get/list/remove): every
  repo, path, service and document as a stable slug (kind repo/dir/service/
  doc/host/other, url, branch, tags, notes); on first load a bundled
  TarelGo project map installs into an EMPTY book (marked `bundled-seed`,
  admin edits always win, `seed=false` disables);
- **the devlog** (`desk_log` op=append/tail/search): a per-project session
  journal in one fs-jailed JSONL stream, retention-capped per slug,
  torn tails skipped;
- **handoff briefs** (`desk_handoff` op=save/show): entry + recent devlog +
  note + next steps folded into a brief file (last N kept per slug) — and
  **`desk_recall`**, the fresh-session loader that hands the whole context
  back: the agent stops being a goldfish;
- **`desk_status`**: every entry with last activity and STALE flags.

Data only — no network, no secrets, nothing executed; refs to repos stay
data, the hands remain `tarelgo-github`/`files-io`. Every path crosses
`ctx.data_path()` plus a base-in-parents re-check; atomic writes; caps on
every field; brand lines `[tarelgo:desk]` + `tarelgo:desk:v1`; events
`custom.tarelgo.desk.{book.changed,log.appended,handoff.saved}`. The
plugin README carries the agent self-release & fork playbook (fine-grained
PAT scoped to the agent's own repos, deploy key for the fork clone,
GitHub App later) — the dangerous push itself stays behind
tarelgo-github's execute-on-approve HITL. Trail examples: morning recall
and evening handoff. Suite: `plugins/tarelgo-desk/tests/` — 29 checks,
ALL GREEN.

### Fixed — the plugin-count drift: one number everywhere

The catalog story had three disagreeing numbers: README said "51 bundled
plugins" while the PLUGINS.md header claimed 56 and listed only 53 rows
(the three transport adapters were never catalogued), and the external API
had no plugin surface at all — the number was never derived from the code,
so it drifted for a week unnoticed. The root cause ran deeper than stale
prose: the three transport adapters declared their manifest secrets in
UPPERCASE (`MAX_BOT_TOKEN`, `WX_APPID`, `WABA_ACCESS_TOKEN`), the kernel's
manifest validator correctly refused them (secret keys are lowercase
snake_case), so the three plugins could not even be discovered — written,
shipped, yet invisible to the panel. The plugins now follow the kernel
contract (lowercase keys everywhere: manifests, `ctx.secret()`, docs,
tests; bridge-side env names such as `TARELGO_BRIDGE_WX_TOKEN` are a
different namespace and stay untouched), all 57 manifests parse again, and
the official-plugins pack copy is fixed in lockstep. Fixed at the root:

- `PluginManager.catalog()` — the DB-free manifest catalog, the single
  source of truth for "how many plugins exist" (never executes plugin
  code, never touches the database);
- NEW door `GET /api/v1/plugins` (scope `plugins:read`) — names, versions,
  summaries, declared actions and the count derived at call time;
  `POST /api/v1/me` reports `plugins` too; the TGS-5 discovery document
  advertises the new scope automatically;
- README (both mentions) and the PLUGINS.md catalog synchronized to the
  real manifest count (57 with the new `tarelgo-desk` — the
  max/wechat/whatsapp adapters finally have catalog rows);
- drift-guard tests: `tests/test_plugins.py` fails when README/PLUGINS.md
  numbers or catalog rows disagree with the manifests on disk; the v099
  suite fails when the door's count disagrees — a stale number is now a
  failing test, not a week-long typo.

## [0.9.6] — 2026-12-18

### Fixed — security hardening (GitHub CodeQL)

Three CodeQL code-scanning alerts on `main` are closed in code — no new
dependencies, no schema/API changes, no plugin-pack churn:

- **Clear-text storage of sensitive information** —
  `plugins/email-link/plugin.py` (py/clear-text-storage-sensitive-data,
  High): the inbox journal now encrypts every line with the kernel Fernet
  master key (`aia/crypto.py`, `data/master.key`, 0600) and creates
  `inbox.jsonl` with 0600 permissions. Legacy plaintext rows written by
  earlier versions stay readable in `email_tail`.
- **Use of a broken/weak cryptographic hash on sensitive data** —
  `plugins/wechat-adapter/main.py` (py/weak-sensitive-data-hashing, High):
  SHA1 is mandated by the WeChat MP server-verification wire protocol and
  cannot be upgraded; the call is annotated `usedforsecurity=False`
  (wire digest, not a KDF) with the rationale documented in the
  docstring. The comparison remains constant-time
  (`hmac.compare_digest`).
- **Information exposure through an exception** —
  `aia/web/routes_ingest.py` (py/stack-trace-exposure, Medium): the
  /ingest door no longer echoes plugin hook error text to the caller.
  The full error stays in the server-side event log; the client receives
  an opaque reason plus a correlation ref
  (`{"ok": false, "error": "plugin hook failed (ref xxxxxxxx)"}`).

VERSION: 0.9.5 -> 0.9.6.

## [0.9.5] — 2026-12-16

### Added — the visitor installer wave

The wave that turns "install on a fresh VPS" into ONE pasted line for ANY
GitHub visitor, with the interactive choices the last mile still needed.
Zero kernel changes besides the VERSION string; the plugins (51) are
untouched; no new dependencies, no new ports, no new daemons.

- **`install.sh` (repo root) — the one-line bootstrap installer.**
  `curl -fsSL https://raw.githubusercontent.com/TarelGo/tarelgo-aia/main/install.sh | bash`
  → the script asks (Enter = default every time): install path
  (`/opt/tarelgo-aia` as root, `~/tarelgo-aia` otherwise), panel port
  (busy ports refused via a real bind probe), listen address
  (`127.0.0.1` private by default, `0.0.0.0` behind a loud warning),
  timezone (server-detected), demo seed, the systemd service (skipped
  cleanly when systemd is absent) and ONE optional LLM API key (hidden
  input). The admin passphrase + TOTP are deliberately NOT asked in the
  terminal — they are created in the browser by the first-run wizard;
  the hidden panel path is generated and printed at the end. Everything
  is scriptable: `--path --port --bind --timezone --demo/--no-demo
  --service/--no-service --service-name --run-as --repo --ref
  --gemini-key --groq-key --openrouter-key --public-url --no-apt --yes
  --dry-run` + env twins (`AIA_PATH AIA_PORT ...`). Safety rails:
  refuses system directories and non-empty targets, offers an UPDATE
  (one `deploy-my.sh` run) when an install already exists, installs
  missing apt packages only when truly missing, creates an
  unprivileged system user on root installs (pip runs as that user),
  writes `.env` 0600 and `data/` 0700, renders the hardened v0.9.4
  systemd unit (home-directory installs relax `ProtectHome` to
  read-only), waits 90 s for `/health` and prints the panel URL +
  SSH-tunnel line. Exit codes 0/1/2/3. Interactive answers are read
  from `/dev/tty`, so the plain `curl | bash` pipe keeps its prompts;
  without a terminal the defaults apply (`--yes` implied).
- **README** — the deploy chapter rewritten as "Install on a VPS — one
  line" (the one-liner, the ask-table, the step-by-step, first login
  via SSH tunnel, the production checklist, the update one-liner,
  uninstall), a table of contents at the top, and a new Troubleshooting
  section (busy port, lost panel path, lost passphrase/TOTP reset via
  the `kv` rows, post-update rollback, disk, exposure question).

## [0.9.4] — 2026-12-16

### Added — the deploy & hardening wave

The wave that turns "update the VPS" into ONE line and closes the
deployment-layer holes the security audit found. Zero kernel changes
besides the VERSION string; the plugins (51) are untouched.

- **`deploy-my.sh` (repo root) — the Architect's one-line deploy.** Single
  instance lock (flock), pre-flight (git checkout root == install dir,
  branch, free disk, systemd unit probe), pre-deploy backup of code + DB
  into `backups/` (5 kept, git-ignored), `git pull --no-rebase` ALWAYS
  (the merge discipline is enforced in the script — a rebase can never
  happen even if the local git config asks for one), pip ONLY when
  `requirements.txt` actually changed (runs as the service user on root
  runs, the venv never becomes root-owned), runtime permission re-assert
  (`.env` 600, `data/` 700, `master.key` 600), restart + `/health` watch
  until it reports the fresh tree's version, and AUTOMATIC ROLLBACK to the
  previous commit (local `reset --hard`; the published history is never
  rewritten) when the health check fails. Parameters on the fly:
  `--dir --service --branch --health-url --health-timeout --pip --skip-pip
  --no-backup --no-rollback --force --no-restart --dry-run --yes`; env
  overrides `AIA_DIR / AIA_SERVICE / AIA_BRANCH / AIA_HEALTH_URL`. Exit
  codes: 0 ok / 1 refused / 2 git failure / 3 deploy failed. A dirty tree
  refuses to deploy unless `--force` stashes it.
- **SECURITY.md** — the public security policy: reporting channel, threat
  model table, the deployment hardening checklist, the kernel "what an
  agent still cannot do" summary, and the honest known trade-offs (panel
  CSP, unpinned requirements, the stdio MCP transport).
- **README** — new "Deploy on a VPS — one line" section (install once,
  `sudo bash deploy-my.sh --yes` forever), the security posture extended
  with the host-isolation and deploy-discipline items.

### Security — the audit fixes (deployment layer)

- **systemd unit**: uvicorn now starts with `--proxy-headers
  --forwarded-allow-ips=127.0.0.1` — behind nginx every visitor used to
  share the address `127.0.0.1`, which let a stranger lock EVERYONE out of
  the panel by failing 5 logins (the rate limiter is per-IP) and made the
  optional IP allowlist and the audit log useless. Plus `ProtectSystem`
  promoted `full -> strict`, and the unit now carries `PrivateDevices`,
  `ProtectKernel*`, `ProtectClock`, `ProtectHostname`, `ProtectProc=invisible`,
  `ProcSubset=pid`, `LockPersonality`, `RestrictSUIDSGID`,
  `RestrictAddressFamilies`, `SystemCallFilter=@system-service`,
  `SystemCallArchitectures=native`, an empty capability set, `RemoveIPC`,
  `UMask=0077` and `PYTHONDONTWRITEBYTECODE=1` (strict filesystem).
- **nginx example**: `X-Forwarded-For $remote_addr` instead of
  `$proxy_add_x_forwarded_for` — a client-spoofed XFF chain would have been
  forwarded to uvicorn and trusted (defeating the rate limiter); the header
  now carries ONLY the address nginx actually saw.
- The kernel itself passed the audit clean: no eval/exec/shell, parameterized
  SQL with whitelisted ORDER BY, per-connect network whitelists, the fs jail,
  the ingest door caps, the HITL/quota/kill-switch stack — confirmed and
  documented in SECURITY.md.

## [0.9.3] — 2026-12-15

### Added — Wave P: the onboarding pair (service-onboarder + task-composer)

Plugin API stays 2.2; 51 bundled plugins; zero new dependencies, ports,
daemons, Docker. `service-onboarder` (free, disabled by default): official
registration checklists for 11 services (`onboard_checklist`) + token
verification against each service's OFFICIAL whoami endpoint BEFORE the
first publish (`onboard_verify`) — non-loopback `api_overrides` are refused
loudly, tokens are scrubbed from every error. `task-composer` (free,
disabled by default): `compose_guide` emits the versioned composer prompt,
`compose_validate` checks the LLM draft against the frozen kernel tree
contract (a plan with side effects and no `wait_approval` is REFUSED),
`compose_submit` hands the approved plan to the kernel as a REAL task
(validator, daily caps, kill switch, HITL all apply). The plan journal
keeps who/when/how-many-steps — never the parameters.

## [0.9.2] — 2026-12-15

### Added — Wave T: the flight recorder (tarelgo-logs v1.2)

The wave that makes the whole pack TESTABLE. The pride finally logs
EVERYTHING in one greppable JSONL stream — and reads it back from
trees. 49 bundled plugins (unchanged count). Plugin API stays 2.2: the
recorder is a PURE plugin, it uses the API 2.0 event-bus subscription
that already exists. The only kernel change is the VERSION string.

- **Bus capture (the recorder subscribes to the kernel event bus)** —
  every LLM call (provider, tokens, duration, failures, blocks with the
  blocker's name), every tool/action call (started / finished with the
  result detail / FAILED / blocked), every HITL approval (requested /
  granted / denied), NEURO chat messages, and the plugin lifecycle
  (loaded / unloaded / FAILED) lands in the same `events.jsonl` as a
  regular record: tag `bus`, event name in `ev`, capped payload in
  `data`. Known events render as short human sentences; unknown or
  future kernel events fall back to a `k=v` rendering so a kernel
  update can never produce unreadable log lines. The manifest declares
  the full kernel catalogue (20 names, including the reserved
  `memory.*` / `rag.*` with no emitters yet — when a future kernel
  starts emitting them, this recorder already listens). `default_on`.
- **Capture modes** — `capture` config: `all` (default; recommended
  while testing), `errors` (only failed/blocked calls and plugin
  failures — quiet production), `off` (only what trees write
  explicitly, the v1.1 behaviour). The `level` config filters WRITING
  for explicit and captured records alike. Every captured field is
  truncated to `capture_max_chars` (default 400) — a 3 000-char prompt
  lands as a stub, the file stays greppable. Bus records never ring
  the dashboard event bell; `echo_bell` stays explicit-only.
- **`log_search`** — substring search (over msg/tag/agent/event) with
  `hours` / `min_level` / `tag` / `agent` / `run_id` filters, up to 200
  hits and up to 5 NEIGHBOURING records per hit for context: "the whole
  story of run 42" is one action. Filtered matches are also returned as
  structured records (`{logs.hits.matches}`) for trees that reason over
  them.
- **`log_export`** — copy the selected records into
  `export-<name>.jsonl` OUTSIDE the rotation (regex-checked name, the
  tree can never name an arbitrary file) — a snapshot to download over
  SSH before a wipe. `{logs.export}` = `{file, count, bytes}`.
- **`log_health`** — the one-glance self-check: files and sizes, events
  seen, errors/warns in the last 24h, the LAST ERROR record, bus
  counters, capture/level settings, `healthy` flag -> `{logs.health}`.
  The first thing to run after a suspicious silence.
- **`log_wipe`** — archives the whole stream (active + rotations,
  oldest first) into one chronological `archive-<ts>.jsonl`, then
  clears it and keeps accepting new records. Refuses loudly without
  `confirm='yes'`.
- **v1.1 surface intact** — `log_event` / `log_mark` / `log_tail` /
  `log_stats` / `log_digest` keep their exact behaviour; `log_tail`
  now returns the MIXED stream (explicit + captured), so the daily
  digest patrol tree reports provider failures and guard blocks too.
- Tests: `tests/test_local_v092.py` — 66 checks ALL GREEN (manifest,
  capture modes, renderers, caps, level filter, search/export/health/
  wipe, mixed tail/digest, garbage-payload safety, real-bus
  integration through the plugin manager, v091 regression era-pin).

## [0.9.3] — 2026-12-15

### Added — Wave P: the onboarding pair (service-onboarder + task-composer)

The wave that answers "plugins or prompts?" with the honest answer:
**both, each for its half of the job.** Registration on GitHub,
Telegram, Notion and friends is HUMAN work (captcha, 2FA, terms of
service — no provider offers a "create account" API, and this pack
ships nothing without one); what a tree can do is guide the human
precisely and verify the result before any publisher trusts it. And a
*complex* task is not one action but a PLAN over many — a plan needs a
thinker (the LLM) and a verifier (code). 51 bundled plugins. Plugin
API stays 2.2: both waves are pure plugins; the only kernel change is
the VERSION string.

- **`service-onboarder` (v1.0.0, free, ships disabled)** — the
  onboarding desk: `onboard_checklist` renders a service's
  registration checklist (OFFICIAL signup URLs, exact steps, the
  credential shape, where it is pasted in AIA, how it is checked) for
  GitHub (+ fine-grained PAT), Telegram bots, Discord bots, Notion,
  Google Cloud service accounts, SMTP app passwords, Mastodon,
  Bluesky, OpenAI, Anthropic and Discourse — and `onboard_verify`
  checks a freshly pasted credential against the service's official
  whoami endpoint (`api.github.com /user`, `/bot<token>/getMe`,
  `/api/v10/users/@me`, Notion `/v1/users`, OpenAI/Anthropic
  `/v1/models`, any admin-allowlisted Mastodon instance). The token
  lives in the declared secrets, is scrubbed from every error and
  never lands in facts or the bell — the result names the ACCOUNT.
  Loopback `api_overrides` for tests/GHES; plain http refused
  everywhere else; direct httpx with in-code host guards (the
  mastodon-publisher posture), zero new dependencies.
- **`task-composer` (v1.0.0, free, ships disabled)** — the
  prompt-plugin for creating complex tasks. `compose_guide` emits the
  versioned composer prompt (the house contract for drafting plans as
  ONE JSON action tree — ops semantics, HITL-before-side-effects,
  draft-first, no inline secrets); the LLM drafts; `compose_validate`
  parses the draft (fences and prose tolerated) and checks it against
  the frozen kernel tree contract (executor/guard ops, the eight
  conditions, depth cap, step cap, `wait_approval` REQUIRED before any
  side-effect action — refuse by default, warn optional); 
  `compose_submit` resolves the target agent from the pride roster
  (params.agent > default_agent config > first active aia-breed) and
  submits through `ctx.tasks_submit` — a REAL kernel task, every
  kernel guard in force (full validator, daily caps, kill switch). The
  plan journal (`plans.jsonl`, fs jail) records who composed what and
  how many steps — never the parameters. The intended chat loop
  (`compose_guide -> generate_text -> compose_validate ->
  wait_approval -> compose_submit`) is a ready run template.
- Tests: `tests/test_local_v093.py` — both manifests against the real
  spec parser, checklist rendering and honesty (unknown service
  refused), LIVE token verification over loopback HTTP servers
  (GitHub/Telegram/Discord/Notion shapes + 401 refusals + the
  token-scrub guarantee), composer guide/validate/submit against a
  stub context (fences, broken JSON, guard-with-executor, step cap,
  HITL refusal and warn mode, agent resolution, kernel-validator
  agreement on a kernel-action plan, journal line), v092 regression
  era-pin.

## [0.9.1] — 2026-12-14

### Added — Wave O2: the conversation pack (ten comment/listen/lead adapters)

The outreach pack let the Pride publish; this wave lets it **show up** —
replies on foreign platforms, keyword ears on the open web, and the
forum swarm's participants recorded as contract-shaped leads. 49 bundled
plugins. `docs/SKILL_CONTRACTS.md` realizes the `social.comment`,
`mention.listen` and `lead.capture` rows.

- **Commenters** — `x-commenter` (`x_comment`: X API v2
  `reply.in_reply_to_tweet_id`, OAuth 2.0 user context), `reddit-commenter`
  (`reddit_comment`: `/api/comment` with `thing_id` targeting, script-app
  OAuth), `telegram-comments` (`tg_comment`: replies in a channel's
  linked discussion group; deleted targets fail loudly — no
  `allow_sending_without_reply`), `discord-comments` (`discord_comment`:
  bot-token replies with `message_reference`, an identity instead of an
  anonymous webhook).
- **Publishers of the same wave** — `x-publisher` (`x_post`: `POST
  /2/tweets` with in-memory token refresh; the ROTATING refresh token is
  kept in the fs jail so scheduled trees survive restarts; 403/429 tier
  refusals are loud and never retried), `reddit-publisher` (`reddit_post`:
  password-grant script app, `self`/`link` kinds, fixed hosts),
  `linkedin-publisher` (`linkedin_post`: the versioned `POST /rest/posts`
  with a pinned `LinkedIn-Version` header, MAIN_FEED payload,
  `x-restli-id` → feed-update URL).
- **Listeners (read-only by design)** — `brand-mention-listener`
  (`mentions_check`: keyword matching over admin-configured feeds,
  news-search RSS included, seen-store dedupe, JSONL journal),
  `hashtag-tracker` (`hashtag_check`: Mastodon public hashtag timelines +
  Bluesky's documented public `searchPosts` — official APIs, no tokens).
- **Leads** — `discourse-lead-tracker` (`discourse_leads`: topic authors
  counted through the loopback Discourse JSON API, NEW participants
  journaled in the `lead.capture` shape `{source, contact, intent,
  payload}`; `leads_tail` replays the ledger; `min_posts` filters
  drive-bys and only recorded authors are marked seen).
- **Fixed** — `resolve_var` now tries the LITERAL dotted key first: the
  v0.9.0 promise "capture the publisher's URL with `{utm.link}`" was
  broken (plugins store dotted names, the resolver only walked nested
  roots). Nested dicts still walk; the kernel `store` action still
  refuses dotted names.
- **Security posture, uniform** — fixed hosts hard-coded (api.x.com,
  oauth.reddit.com, www.reddit.com token door, discord.com,
  api.telegram.org, api.linkedin.com, public.api.bsky.app);
  admin-configured targets (feed hosts, Mastodon instances, a remote
  Discourse) are doubly guarded — https-only outside loopback AND
  `allowed_hosts`. Listeners never post. Credentials are
  Fernet-encrypted and scrubbed from every error; every config key
  carries a `tip:` hover tooltip (API 1.2).
- **Docs** — README chapter "The conversation pack"; per-plugin READMEs
  with permissions tables, credential walkthroughs (PKCE for X, script
  apps for Reddit, read-only keys for Discourse) and tips.

### Removed

Nothing. No plugin was retired; the kernel surface grew by one lookup
line, nothing else.

## [0.9.0] — 2026-12-14

### Added — Wave O: the outreach pack (11 free publish adapters, zero kernel changes)

The Pride talks to the rest of the world. Eleven new free plugins under
the five documented **TarelGo skill contracts** (new
`docs/SKILL_CONTRACTS.md`: `content.publish`, `social.comment`,
`message.send`, `lead.capture`, `mention.listen`) — one small folder
per platform, base parameters shared across every adapter, so a tree
written against one platform re-points at another by swapping the
action name. The kernel logic did not change; only the release-train
version moved. 39 bundled plugins.

- **Publishers to blogs** — `wordpress-publisher` (REST + Application
  Passwords, categories/tags resolved by NAME, draft-first),
  `ghost-publisher` (Admin API, five-minute HS256 JWT minted with
  stdlib hmac, tags by name), `medium-publisher` (author id cached,
  markdown/html, 5-tag cap), `devto-publisher` (Forem API, 4-tag cap,
  canonical URLs), `hashnode-publisher` (GraphQL `publishPost`, tags by
  slug).
- **Broadcast publishers** — `telegram-publisher` (formatted Bot API
  posts; ops traffic stays with notify-hub), `discord-publisher`
  (incoming webhook with `?wait=true` message ids),
  `mastodon-publisher` (visibility/CW/language, Idempotency-Key dedupe),
  `bluesky-publisher` (revocable app password, cached session with a
  clean 401-retry, reply threading resolved via `getRecord`),
  `vk-publisher` (`wall.post`, attachments, scheduled `publish_date`).
- **The utility** — `utm-link-builder` (`utm_build`: deterministic UTM
  tagging with re-tag cleanup, zero network).
- **Security posture, uniform** — fixed-API hosts are hard-coded
  (dev.to, Medium, Hashnode, VK, bsky.social, api.vk.com,
  api.telegram.org, Discord webhooks); admin-configured targets
  (WordPress, Mastodon, Ghost, self-hosted Bot API) are doubly guarded:
  `site_url`/`instance_url`/`admin_url`/`api_base` AND an
  `allowed_hosts` config (wildcards, https-only except loopback).
  Secrets stay Fernet-encrypted and scrubbed from every error; every
  config key carries a `tip:` hover tooltip (API 1.2).
- **Docs** — README chapter "The outreach pack"; per-plugin READMEs
  with permissions tables, setup walkthroughs and tips.

### Not added on purpose

`email-sender` (Pro `smtp-mailer` covers it), `webhook-publisher`
(Pro `webhook-out`), `rss-content-curator` (Pro `rss-monitor-pro` +
free `rss-reader`), `discourse-writer`/`discourse-monitor` (kernel
`discourse_post_topic` / `discourse_post_reply` / `discourse_read_topic`
since v0.8.0). The comment/lead waves (O2/O3) are mapped in
`docs/SKILL_CONTRACTS.md`.

## [0.8.0] — 2026-12-14

### Added — Wave P: the forum swarm (squads + the conversation guard + the hunters' landing)

The pride grows into a managed multi-team formation. One AIA now leads
SEVERAL squads at once (a forum swarm on your Discourse, a hunter team on
the outside web), the classic AI-to-AI ping-pong dies at the kernel level,
and the hunters finally have a landing action. Plugin API 2.1 → **2.2**
(one additive primitive, `ctx.pride_control`); 28 bundled plugins (the
free `telegram-link` rides 2.2 with the chat levers).

- **Squads (core)** — every agent carries an optional `squad` label
  (in-place migration; the form, the registry filter/column, clone and
  YAML export/import all carry it). `scheduler.tick()` skips the agents
  of a paused squad (`kv paused_squads`, case-insensitive) while the rest
  of the pride keeps working; the Patrol page gained a **Squad control**
  card (pause/release with a tooltip) and a squad badge per row.
- **The conversation guard (core, kernel-level by design — the write
  path stays where the idempotency ledger lives)**:
  - `discourse_post_reply` reads `pub_dedup` instance-wide:
    `pride_cooldown_min` (default `AIA_PRIDE_COOLDOWN_MIN=45`) skips the
    reply with `ok=true`, zero HTTP calls and no quota burned, when ANY
    agent of this instance posted into the SAME topic minutes ago — two
    AIKI can no longer ping-pong. A human Approve on a propose-mode reply
    overrides the cooldown (the verdict wins).
  - `max_per_topic` caps ONE agent in ONE topic per day with a loud
    refusal and an event-bell warning (default
    `AIA_PRIDE_MAX_PER_TOPIC=0`, off).
  - `discourse_read_topic` gained `last_posts: N` — a "who said what"
    transcript of the thread's last N posts (oldest first, per-post cap,
    external-origin provenance) instead of the first-post excerpt: the
    reply continues the conversation instead of answering the OP again.
- **`discourse_post_topic` (core action)** — the hunters' landing: creates
  a NEW topic (title + text + optional `category_id`) via the Gate proxy
  with the native Discourse create-topic body; same ledger, same guards
  (idempotency by title+text with `topic_id=0`, one `max_per_day` across
  replies AND topics, propose-mode HITL pause, per-agent identity
  headers). `facts.posted_today` sees it as a real publish.
- **`ctx.pride_control()` (Plugin API 2.2)** — permission-gated
  (`permissions.pride`) read/flip of the pride's run state:
  `state` / `stop_all` / `resume_all` / `squad_pause` / `squad_resume`;
  every flip is announced in the event bell with the actor. The bundled
  user is the free **telegram-link v1.1** — `/stop`, `/go`, `/squads`,
  `/squad <name> off|on` drive the REAL levers from the phone; `/status`
  now shows the kill switch and the paused squads.
- **UI** — tooltips on every new control (squad field, squad filter,
  Patrol squad card/buttons, the STOP ALL button explains the difference
  between the kill switch and a squad pause).
- **Docs** — the README grew the **Forum swarm playbook** (one worker =
  one forum account, the swarm squad, the hunter squad, the regulation
  levers table, memory notes for a 2 GB VPS); `docs/PLUGIN_API.md`
  documents API 2.2; `.env.example` carries the two new guard variables.

### Test coverage

`tests/test_local_v080.py` — **55 checks, ALL GREEN**: squads (db round-trip,
the kv parsing, the REAL scheduler tick skipping a paused squad and firing
a free one, the snapshot), the conversation guard (skip with ok=true and
no quota burn, the bell entry, `pride_cooldown_min: 0` disabling, the
human-Approve override publishing the SAVED draft, `max_per_topic`
refusal), the transcript (last-N only, oldest first, unchanged default
behavior, N beyond the thread capped), `discourse_post_topic` (identity
required, title required, category validated, the exact Gate body
{title, raw, category}, the topic ledger row, idempotency, one
max_per_day ledger, propose-mode), `pride_control` (permission gate, all
five actions with bell entries, unknown action refused, the kill switch
blocking the runner), the telegram-link command plumbing, plus the
v0.7.2 suite as regression (era pins only: VERSION 0.7.2, Plugin API 2.1).

## [0.7.2] — 2026-12-14

### Added — Wave S4: the security finale (all default ON, free; kernel untouched)

The plugin program closes: 23 → **28 bundled plugins**, the whole
part1/part2 spec covered except `rag-embedding-guard` (honestly
deferred: the kernel has no RAG emitters yet — the `rag.*` events are
reserved, a plugin there would be dead code; it lands together with
the future RAG subsystem).

- **`memory-guard` v1.0** — the long-term memory guard (part1 2.1,
  poisoned memory = delayed injection). The `store` action is the
  agent's memory plane: every write is screened for the injection
  families (instruction overrides, role hijacks, prompt fishing,
  exfiltration bait, dangerous payloads, invisible characters) and
  recorded in a JSONL store history (values capped, secret SHAPES —
  never the secrets). observe (default) marks `meta.security.memory`
  and emits `custom.memory.finding`; `guard` BLOCKS the poisoned write.
  `mem_restore` re-stores the PREVIOUS value of a variable from the
  history — the rollback the spec asks for. Priority 95, fail-closed.
- **`plugin-supply-chain-guard` v1.0** — the supply-chain watcher
  (part1 2.2). Pins a SHA-256 fingerprint (manifest + entry) of every
  plugin at first sight; re-checks on every `plugin.loaded` event — a
  file swapped on disk between restarts fires `custom.supplychain.
  changed` and a bell entry (error level in `strict`). A static
  permission review flags the risky combos (network+secrets,
  fs+network, tasks+network, ingest without approvals).
  `supply_repin` is the deliberate accept-after-review. Fail-open,
  no network, bounded state.
- **`multimodal-preprocessor` v1.0** — the hidden-text extractor
  (part1 2.3), stdlib-only: PNG tEXt/iTXt/zTXt metadata chunks, JPEG
  COM segments, GIF comments, SVG text/title/desc + comments, HTML
  comments and display:none blocks, and the Tj/TJ text objects of
  (raw or Flate-compressed) PDF streams. `mm_extract` hands the tree
  a capped, screened text chunk (`run_ctx.mm_text`,
  `facts.mm_findings`, `custom.mm.finding`); oversized files refuse.
  Action-only: trees decide when to preprocess.
- **`compliance-evidence-chain` v1.0** — the tamper-evident twin
  journal (part2 2.1). Every tool call and LLM call lands in an
  append-only HASH-CHAINED JSONL (`hash = SHA-256(prev_hash + body)`),
  size-rotated, chain continued across rotations; entries carry a
  coarse OWASP Agentic Top 10 label. `evidence_verify` re-walks the
  chain (intact, or the exact seq where it breaks);
  `evidence_bundle` exports an offline-verifiable slice. Fail-open by
  nature — evidence never delays real traffic. Priority 950.
- **`session-isolation-guard` v1.0** — the cross-session leak detector
  (part2 2.2). Indexes per-session content hashes (kernel-marked
  untrusted chunks + prompt shingles) in a BOUNDED, memory-only,
  TTL'd window and flags any hash resurfacing in a DIFFERENT session —
  fingerprinting and cross-tenant probing become visible. observe
  (default) marks + emits `custom.session.overlap`; `isolate` blocks
  the foreign-content call. Priority 95 — BEFORE prompt-injection-guard,
  because the guard's spotlighting envelope carries a per-call nonce:
  the RAW external content is what correlates, the envelope never does.

### Tests

`tests/test_local_v072.py` — **41 checks, ALL GREEN**: 28 manifests,
the five surfaces, poisoned-memory observe/guard + mem_restore, the
supply-chain drift + repin + risky-combo review, all four extracted
text layers screened, the evidence chain intact over real traffic and
broken at seq 1 by a tampered line, cross-session overlap in the real
chain (observe + isolate), a REAL run caught by the layered defense,
and the v0.7.1+v0.7.0 suites passing with exactly their era pins.

## [0.7.1] — 2026-12-14

### Added — Wave S3: security part 2, the priority trio (all default ON, free)

- **`tool-call-policy-enforcer` v1.0** — deterministic policy on every
  tool call BEFORE execution (the part2 spec: no second LLM, nothing a
  prompt can talk around). Declarative rules per action and a global
  fallback: `in` / `not_in` / `host_in` (wildcards) / `prefix` /
  `prefix_deny` / `regex_deny` / `max_len` matchers plus
  `strings_deny` forbidden tokens; a hardcoded always-on baseline (the
  cloud metadata IP, path traversal in path-ish params) flags even with
  an empty policy. In `enforce` mode it BLOCKS violations and CLEANS
  the call: ghost params the LLM invented beyond the schema are
  stripped (`strip_unknown`, kernel schema table + policy), oversized
  strings truncated. Ships in `observe` (zero defaults: marks
  `meta.security.enforcer`, emits `custom.enforcer.blocked` /
  `custom.enforcer.cleaned` for the audit journal, touches nothing).
  `wait_approval` and approved reruns always pass. Priority 90 —
  before the guard; fail-closed.
- **`behavioral-anomaly-detector` v1.0** — the drift sensor (part2:
  static rules miss slow drift). Learns a per-agent behavioral
  fingerprint from real traffic — tools, transitions (bigrams), http
  hosts, run width — bounded state in the fs jail (one JSON file,
  at most one write/second). After the learning window (`learn_days`,
  0 = pure profiler) the CHECK-before-LEARN order flags:
  `unfamiliar_tool` (seen < min_seen), `unusual_sequence` (transition
  never recorded, after min_events), `new_host` (http_call to a host
  the profile never saw), `burst` (more than burst_cap tool calls in
  one run). Observation only — marks `meta.security.anomaly` and emits
  `custom.anomaly.detected`; never blocks; the profile keeps learning
  so legitimate drift becomes the new normal. Priority 130; fail-open.
- **`security-regression-runner` v1.0** — the proof that protection
  actually works (part2: defenses can silently rot during updates).
  `sec_regress` replays a library of known attacks against the LIVE
  kernel chains (`before_llm_call` / `before_tool_call` with the real
  plugins in their real order; no LLM is called, nothing executes):
  prompt-injection override (flagged/blocked by the guard), untrusted
  leak + exfiltration bait (`contained` — the spotlighting envelope is
  asserted structurally: with no guard the raw text passes and the
  scenario goes red), secret echo (dlp marks), metadata probe +
  traversal (the enforcer baseline flags), benign traffic (allowed).
  Expectations are honest to the shipped defaults (`observe` modes) and
  the admin tightens them as modes tighten; `scenarios_json` extends
  the library; every report lands in a JSONL history — an update that
  weakens the posture shows up as a red diff line.

### Tests

`tests/test_local_v071.py` — **40 checks, ALL GREEN**: 23 manifests,
the trio's manifest surface, the enforcer baseline + declarative rules
in observe and enforce (block with the rule named, ghost params
stripped, truncation), wait_approval/approved-rerun pass, the detector
learning window → CHECK-before-LEARN anomalies (unfamiliar tool,
sequence, host, burst, learn_days=0), the regression runner against
the live chains (10/10 on shipped defaults, tampered expectation fails
the report, custom scenarios extend), a REAL run blocked by the
enforcer in enforce mode and untouched in observe, and the v0.7.0
suite passing with exactly its two new era pins.

## [0.7.0] — 2026-12-14

### Added — Wave W: Plugin API 2.1, the LLM-router extension point

- **`provider_select` decision hook** — one new OPTIONAL decision point
  in the LLM call path. Before the kernel walks its built-in provider
  OR-chain it runs the `provider_select` chain with the call's public
  meta (agent_id, agent_name, run_id, task_id, source). A router plugin
  may MODIFY the payload with a complete dynamic provider spec —
  `{provider: {name, kind, base_url, model, key, timeout, params},
  fallbacks: [...]}` — and the kernel serves the call through it first,
  fallback specs next (max 3, deduplicated), built-in providers last.
  Every attempt is one trace line; a failed route never fails the call.
- **Dynamic provider execution** — the kernel gained the `anthropic`
  flavor (`/v1/messages`, x-api-key + anthropic-version) and generic
  OpenAI-compatible execution for dynamic specs; `gemini` reuses the
  built-in flavor. Parameterized timeouts per spec (clamped 5..300 s).
- **Defensive spec validation** (`aia/engine/providers.py`): kind
  allowlist (`openai | gemini | anthropic`), https everywhere except
  loopback (that is where local LLM servers live), the cloud metadata
  IP refused by name, non-empty model required, `model` can never be
  smuggled through params, scalar-only params, name capped, max 4
  attempts per call. A bad spec is ignored, not trusted.
- **Security unchanged**: the `before/after_llm_call` chains keep
  wrapping every dynamic call exactly as around built-in ones;
  `meta["_internal"]` traffic (the kernel's own LLM judge) bypasses
  `provider_select` like every other decision point. No subscriber =>
  the pre-2.1 chain, byte for byte.
- **`ops` source label** on the order-draft LLM call so routers can
  steer the ops surface deliberately.
- Plugin API version bumped to **2.1**: plugins may declare
  `api: ">=2.1"` and refuse cleanly on older kernels. All 2.0 manifests
  load unchanged.

### Tests

`tests/test_local_v070.py` — **35 checks, ALL GREEN**: manifest parsing
of the new hook, the full dynamic-spec validation matrix, and the
integration under the real kernel — a stub router plugin pins a local
stub LLM and a REAL task run's `generate_text` call lands on
`ways:local` (trace + the pinned model on the wire), chat-source calls
ride the NEURO binding, the fallback spec serves when the pinned route
500s, bad specs are ignored, the security chain still blocks a steered
call carrying a dangerous word, internal traffic bypasses the router,
unbound calls ride the pre-2.1 chain, and the v0.6.1 suite passes with
exactly its era pins.

## [0.6.1] — 2026-12-14

### Added — Wave S2: the security wave's second layer (all default ON, free)

- **`security-audit` v1.0** — the flight recorder. Subscribes to the
  kernel event bus and appends one JSON line per event to
  `data/plugins/security-audit/audit.jsonl` (`{ts, seq, event, data}`,
  the stable v1 bus envelope). The `security` scope (default) records
  blocked/failed LLM and tool calls, the full HITL approval trail
  (requested/granted/denied), plugin failures and the `custom.*` findings
  of the bundled security plugins; the `all` scope (applied on reload)
  additionally records every started/finished call and agent message.
  Size rotation (`max_mb`, default 20) with bounded retention
  (`keep_rotations`, default 5). It decides nothing — pure observation,
  fail-closed by manifest, zero network, zero new dependencies.
- **`dlp-redaction` v1.0** — data-loss prevention on four screening
  surfaces: LLM input (prompt + kernel-marked untrusted chunks), LLM
  output (the draft before it flows into publish actions), rendered tool
  params (the publish path) and tool results (the read path, e.g. a
  read `.env`). High-precision secret families (private keys, AWS keys,
  `sk-` API keys, GitHub/Slack/Google/Telegram tokens, JWTs, bearer
  headers, password fields) plus opt-in PII (`families: secrets,pii`
  adds emails and Luhn-verified bank cards — version numbers stay clean).
  Modes: `observe` (default — find, mark `meta.security.dlp`, emit
  `custom.dlp.finding`, change nothing), `protect` (redact secrets in
  untrusted input / output / params / results; the admin prompt is only
  scanned), `strict` (redact secrets+PII on every surface, including the
  prompt, and BLOCK any payload at/above `block_threshold` — a dump, not
  a leak). The system prompt is never modified; `wait_approval` and
  approved reruns always pass. Fail-closed, zero network.
- **`resource-limiter` v1.0** — the OWASP LLM10 (Unbounded Consumption)
  governor: per-run budgets keyed `source:run_id` for LLM calls, tool
  calls and tokens. Tokens are estimated BEFORE each call (chars/4 over
  prompt + system + untrusted — a huge request is caught before it is
  paid for) and RECONCILED from the real usage the kernel emits on
  `llm.call.finished` (no double counting; blocked/failed calls keep
  their estimate — a limiter may over-count, never under-count). An
  optional global `daily_token_budget` rides the kernel kv store
  (`limiter:daily:<date>`) — it survives restarts and covers ALL runs
  together. Overflow policy: `flag` mode (default) MARKS LLM overflows
  (an LLM call cannot pause) and HALTs the next tool call for a human
  "approve to continue" — each approval lifts the caps by
  `grace_tool_calls`; after `max_continuations` (default 2) approvals the
  next overflow is BLOCKED even in flag mode. `block` mode refuses
  outright. `wait_approval` is free; the kernel's internal security
  traffic (`meta["_internal"]`) bypasses hooks and is never counted.
  Every overflow emits `custom.limiter.exceeded` for the audit journal.
  Fail-closed, zero network.

### Compatibility

- Kernel unchanged from 0.6.0 (Plugin API 2.0); the three Wave S2
  plugins are new bundled packages (17 → 20).
- All three ship `default_on` with zero-behavior-change defaults
  (`security-audit` observes, `dlp-redaction` observes,
  `resource-limiter` budgets sit above normal workloads), so existing
  agents, trees and v0.4.3+ plugins keep running without edits.
- The v0.6.0 suite re-run on the new build fails only on its two
  era-pinned checks (version string, plugin count) — no regressions
  (asserted by `tests/test_local_v061.py` itself).

### Tests

`tests/test_local_v061.py` — **97 checks, ALL GREEN**: manifests (the
Wave S2 trio parse, their permissions/events/failure policies, chain
order guard < limiter < dlp, default_on auto-enable), the audit journal
(line shape, scope filtering, scope=all on reload, size rotation +
pruning), the dlp detector families (incl. Luhn gating and the PII
opt-in), the dlp policy through every hook (observe/protect/strict,
dump blocking, wait_approval and approved reruns), the limiter
(counting, estimate→real reconciliation, flag-mark vs halt, the grace
lift, bounded continuations, block mode, the daily budget,
wait_approval), integration under the real kernel (`providers.ask`
counting, `run_action` redaction and refusal, a REAL run pausing on its
tool budget and finishing ok after the approval, a strict-dlp leaking
run failing), the audit trail capture, and the v0.6.0 regression
(expected era-pin failures only).

## [0.6.0] — 2026-12-14

### Added — the security kernel (Plugin API 2.0)

- **Kernel decision hooks.** Four ordered hook points around the two kinds
  of agent traffic: `before_llm_call` / `after_llm_call` (wrapped around
  the whole provider OR-chain in `providers.ask`) and `before_tool_call` /
  `after_tool_call` (wrapped around every action through `run_action`).
  Chain order = manifest `priority` (lower first, name tie-break). Verdicts:
  `allow / modify(payload) / block(reason) / halt(reason)` — `halt` reuses
  the v0.3.0 HITL machinery (`ApprovalNeeded(rerun=True)`): a flagged action
  pauses the run, an approving verdict re-runs the node once with
  `meta["_approved"]` set, a rejecting verdict fails it.
- **The event bus** (`aia/plugins/events.py`). The kernel emits a stable,
  versioned envelope (`v1`, ~8 KB data cap, inline handlers with crash
  isolation): `llm.call.*` (incl. `blocked`), `tool.call.*` (incl.
  `blocked`), `approval.requested/granted/denied`, `plugin.loaded/
  unloaded/failed`, `agent.message.received/sent`; memory/rag events are
  reserved for the coming subsystems. Plugins subscribe via
  `ctx.on_event` (manifest-gated) and may emit `custom.*` events via
  `ctx.event_emit`.
- **Data provenance** (`aia/plugins/provenance.py`). The trust rule is now
  kernel behavior: anything the agent did not write and that is not the
  system prompt is UNTRUSTED DATA; `external`-origin chunks (freshly read
  pages/topics) ride every LLM hook payload in `meta.untrusted`.
- **`wait_approval` as a general plugin primitive**: a run-less approval
  (`ctx.approval_request` → `ctx.approval_result`), announced by every HITL
  transport, resolved from the panel, TTL fail-safe unchanged; the
  `plugin` column now records the creator.
- **Per-plugin failure policy**: `on_failure: fail-open | fail-closed` —
  a crashed or timed-out security hook blocks (fail-closed) or logs and
  continues (fail-open); a degraded plugin stops deciding until reloaded.
- **Manifest 2.0 fields** (all optional, pre-2.0 manifests load
  unchanged): `priority`, `hooks`, `events`, `on_failure`, `default_on`
  (enabled automatically on first discovery; the admin's disable decision
  survives rescans), `provides_ui_config`. Plugins page shows the security
  surface (hooks, priority, failure policy, events, default-on badge).
- **NEURO chat rides the same chain** (meta.source=chat), and NEURO
  messages hit the bus for the audit wave.

### Added — prompt-injection-guard v1.0 (default ON, free)

- The flagship security plugin, bundled and auto-enabled on fresh
  installs, fail-closed by manifest. Five layers: (1) spotlighting — every
  untrusted chunk wrapped into `<UNTRUSTED_DATA_{nonce}>` envelopes with a
  system-prompt rule; (2) pattern detection — instruction overrides, role
  hijacks, system-prompt fishing, exfiltration, shell/SQL/HTML/eval
  payloads, base64 blobs, delimiter-escape attempts, invisible
  (zero-width/bidi) characters, canary probes; (3) optional LLM judge
  (off by default, sha256-cached, non-recursive via `meta["_internal"]`);
  (4) per-run canary tokens planted into the system prompt — a leak in the
  output fires the policy (LLM07 detector); (5) policy
  `allow / flag / block` (default block): flag HALTs suspicious tool calls
  for a human verdict. Plus the output check (LLM02): shell/SQL/HTML/eval
  constructs in the model draft can be flagged or blocked before they flow
  into publish actions. Config on the Plugins page: `mode`, `strictness`,
  `judge`, `output_check`. Zero network for the base layers, zero new
  dependencies, zero new ports/daemons.

### Compatibility

- Plugin API bumped 1.4 → 2.0. All 16 bundled pre-2.0 plugins load
  unchanged (validated by the v0.5.1 suite re-run: only its two
  era-pinned checks — the version string and the plugin count — differ).
- With no security plugin loaded, prompt assembly is byte-identical to
  v0.5.1 (raw concatenation, "Freshly read material:" framing kept).

### Tests

- `tests/test_local_v060.py` — 111 checks, ALL GREEN: manifests (2.0
  fields, rejections, 17 bundled), event bus (envelope, capping, crash
  isolation, manifest gating), hook chain (order, modify chaining, block
  short-circuit, fail-closed/fail-open crashes, degraded skipping),
  providers.ask integration (spotlighting, block/flag/allow, canary leak,
  output check, internal bypass, byte-compat), run_action integration
  (halt → real approval row → one-shot rerun, retroactive result block,
  tool.call.* events), the guard unit (every detector family,
  strictness thresholds, wait_approval skip, run-less approvals,
  default_on lifecycle), and two end-to-end REAL runs (pause → approve →
  ok; pause → reject → fail; block mode fails without pausing).

## [0.5.1] — 2026-12-13

### Added

- **email-link plugin (free) — the email HITL transport + inbox watcher.**
  The transport trio is complete: Telegram (telegram-link), Discord
  (discord-approval) and plain old email. Pending human verdicts are
  announced by mail (one digest per batch, never per approval) and
  resolved by REPLY — `approve 12` / `reject 12` (ok / no / yes work too,
  the subject line counts) from an allowlisted sender, applied through
  ctx.approval_resolve() and attributed `email:<sender>`, with a
  confirmation mail back. The inbox watcher journals every unseen message
  into the fs jail (`inbox.jsonl`) and — when a `watch_json` rule matches
  (from_contains / subject_contains) — fires a REAL reaction task with
  {{mail_from}} / {{mail_subject}} / {{mail_snippet}} / {{mail_date}}
  injected. Raw stdlib sockets (smtplib / imaplib): multipart MIME,
  RFC2047 subjects and HTML bodies handled without new dependencies, one
  fresh IMAP connection per cycle (no stale sockets), messages flagged
  \\Seen before acting (a crash can never re-loop a verdict), passwords
  Fernet-encrypted and scrubbed from every error. Read-only actions:
  `email_approvals` and `email_tail`. NOT included on purpose: arbitrary
  mail from trees (Pro smtp-mailer's email_send) and inbox facts for
  IF-ELSE trees (Pro email_inbox_check) — the Free/Pro line stays honest.
- **rss-reader plugin (free) — feeds in, events out.** RSS 2.0 + Atom
  parsed with stdlib xml.etree (titles, links, guids, summaries, dates —
  namespaces normalized away). The poller sweeps the feeds declared in
  the Fernet-encrypted `feeds_json` secret, journals every new item into
  the fs jail (`feeds.jsonl`) and a feed's optional trigger submits a REAL
  kernel task via ctx.tasks_submit() with {{item_title}} / {{item_link}} /
  {{item_summary}} / {{item_id}} / {{feed_id}} injected; per-feed
  `max_per_hour` (default 10) keeps a chatty feed inside the kernel's
  daily task cap, and an exhausted hour degrades to journal-only — the
  item is never lost. One shared seen-store (SQLite, 500 rows kept per
  feed): an item surfaces in exactly ONE report — poller trigger or
  patrol-tree digest, whoever polls first; `rss_poll` with
  `fresh_only:false` reads the latest items without touching the store.
  Tree actions: `rss_poll`, `rss_tail`.
- **page-watch plugin (free) — who moved my page.** Diff monitoring with
  zero new dependencies: pages from the `pages_json` secret are fetched
  (3 MB cap), stripped with the stdlib HTMLParser (script/style skipped,
  title captured), whitespace-normalized and SHA-256 hashed against the
  stored hash. The first check records a baseline and never alerts; a
  changed hash journals (`pages.jsonl`), warns in the bell and fires the
  page's trigger task with {{page_id}} / {{page_url}} / {{page_title}} /
  {{page_text}} / {{page_hash}} injected; a moved url re-baselines
  instead of faking a full-page change; a transient 503 keeps the old
  hash (no phantom diffs). Per-page `interval_min` (default 30, floor 5)
  on a gentle 30-60 s tick. Tree actions: `page_check` (manual check that
  marks the hash, never triggers) and `page_tail`.
- Tests: `tests/test_local_v051.py` — Wave B unit suite, ALL GREEN:
  email-link (verdict by reply end to end with a fake IMAP transport —
  announce digest, allowlist enforcement, subject-line verdicts,
  confirmation mail, no-From mail tolerated; watch rule -> REAL task with
  injected placeholders; journal + email_tail readback), rss-reader
  (RSS 2.0 and Atom parses against a live stub server, unseen-only
  fresh_only semantics both ways, trigger task with placeholder
  injection, hourly cap -> journal-only degradation, rss_tail), page-watch
  (baseline -> unchanged -> CHANGED -> re-baseline flow against a live
  stub, trigger fired once with {{page_url}}/{{page_text}} injected,
  url-move semantics, page_check never triggers, page_tail).
  Historical suites synced (version line, 16 manifests).

### Changed

- README: the bundled plugin map now lists sixteen plugins with the Wave B
  additions and the full action index (`email_approvals`, `email_tail`,
  `rss_poll`, `rss_tail`, `page_check`, `page_tail`); the transport story
  in the docs now names all three free HITL channels.

## [0.5.0] — 2026-12-13

### Added

- **Plugin API 1.4 (kernel) — the ingest door.** One public, token-gated
  endpoint `POST /ingest/<plugin-name>` hands INBOUND webhooks to a
  plugin's `on_ingest(ctx, event)` hook — the receiving half of every
  integration (Discourse, GitHub, generic hubs). The kernel door
  guarantees the order: 404 (unknown/disabled/no-permission, nothing
  leaks), 403 (bad per-plugin bearer key, Fernet-encrypted at rest and
  copy-pasteable as a full URL on the Plugins page), 413 (body above
  `AIA_PLUGIN_INGEST_BODY_CAP`, default 64 KB), 429 (per-plugin daily cap
  `AIA_PLUGIN_INGESTS_PER_DAY`, default 500), 200 accepted, 500 failed —
  callers like Discourse retry on non-2xx, so a transient plugin outage
  never eats a webhook silently. The event dict carries ip, lowercased
  headers, query, parsed JSON and raw text; the hook runs on the shared
  plugin worker pool with the standard timeout, and every rejection lands
  in the event bell.
- **notify-hub plugin (free) — TarelGo Notify Hub.** The pride's single
  notification dispatcher: trees call `notify_send` and the hub does
  dedupe (24 h window), queueing in SQLite inside the fs-jailed data dir,
  delivery on a worker thread, retries with growing backoff, failure
  parking with the error in the queue DB, and `notify_status` stats for
  patrol trees. Four channel types, admin-configured in the
  Fernet-encrypted `channels_json` secret: telegram (self-hosted Bot API
  supported), discord (incoming webhook), smtp (starttls/ssl/plain) and
  discourse (personal messages through the admin API key). A slow relay
  never stalls a run — delivery is asynchronous by design.
- **webhook-hub plugin (free) — the universal inbound receiver.** Admin-
  defined hooks in the `hooks_json` secret, each with optional HMAC-SHA256
  verification (`x-hub-signature-256` or a custom header), IP allowlists
  (CIDR), a per-hook hourly cap and duplicate suppression (identical body
  within 1 h — GitHub retries). Mode `log` journals the delivery into the
  fs jail (`ingested.jsonl`); mode `task` submits a REAL kernel task via
  the API 1.3 hook with the payload injected into the tree
  (`{{hook_json}}` / `{{hook_raw}}` / `{{hook_ip}}` / `{{hook_id}}`).
  `hub_tail` reads the journal back into `{hub.events}` for digest trees.
- **discourse-bridge plugin (free) — maximum Discourse, inbound half.**
  Verified Discourse webhooks IN (X-Discourse-Event-Signature HMAC,
  dedupe by event id over 24 h, category allowlist + keyword watchlist,
  every delivery journaled and rotated) and reads OUT:
  `discourse_latest`, `discourse_search`, `discourse_topic` (HTML stripped
  into `{discourse.text}`) and `discourse_digest` (fresh topics over a
  window, size-capped). A watch hit can trigger a REAL reaction task with
  `{{topic_id}} / {{topic_title}} / {{topic_url}} / {{post_raw}} /
  {{username}}` injected — the flagship chain composes kernel actions:
  read -> think -> wait_approval -> discourse_post_reply. The write side
  stays in the kernel where the idempotency and HITL guards live.
- **telegram-link plugin (free) — the full assistant bot.** Long polling
  (no webhook, no open ports) against `AIA_TG_API_BASE` (self-hosted Bot
  API servers supported). Commands: `/status` (pending approvals + the
  pride roster via the API 1.3 hooks), `/approvals` (full drafts),
  `approve <id>` / `reject <id>` HITL verdicts attributed
  `telegram:<uid>`, `/task <id>` (last runs), `/ask <question>` (a REAL
  task drafts the answer into the chat; `ask_tree_json` overrides the
  built-in generate_text -> tl_send chain), `/remind HH:MM | +30m | +2h
  <text>` (persisted in the fs jail, fired by the poller). One token,
  one poller: enabling both telegram-link and telegram-approval on the
  same token is detected (409 Conflict) and explained in the bell — the
  kernel stays healthy either way.
- Tests: `tests/test_local_v050.py` — 86 checks, ALL GREEN: the ingest
  door against the real TestClient app (auth, caps, disabled-plugin
  semantics, honest 5xx), webhook-hub (HMAC valid/invalid, allowlists,
  hourly caps, dedupe, task mode with REAL runs and placeholder
  injection), discourse-bridge (signature verification, duplicate
  suppression, keyword watch -> reaction task, latest/search/topic/digest
  against a stub forum), notify-hub (all four channels against Bot API /
  Discord / SMTP-fake / Discourse-PM stubs, dedupe, retry rounds, queue
  cap, stats), telegram-link (every command, reminder firing, /ask end to
  end, and the full HITL announce -> approve -> resumed-tree chain).
  Historical suites synced (version line, Plugin API 1.4, 13 manifests).

### Changed

- README: the bundled plugin map now lists thirteen plugins with the
  Wave A additions and their composition patterns; docs/PLUGIN_API.md
  documents the 1.4 surface (the `on_ingest` hook, the door semantics,
  the trust-model posture); the Plugins page shows the copy-paste ingest
  URL for ingest plugins and the full tasks/pride/ingest permission lines.

## [0.4.5] — 2026-12-12

### Added

- **Plugin API 1.3 (kernel) — the task/pride pair.** Two new manifest
  permissions and three context capabilities, deliberately tiny:
  `permissions.tasks` unlocks `ctx.tasks_submit()` (creates a REAL task
  row and starts its run in a kernel-owned thread — the same door the
  admin's own "Run" button uses) and `ctx.tasks_status()` (the last runs
  of one task, so a remote caller can poll what happened);
  `permissions.pride` unlocks `ctx.pride_list()` (the read-only roster:
  every agent with breed, status, tags and its active task count). The
  kernel keeps every guard: the tree passes the standard validator (depth
  and action fuses), the agent must exist and be active, task names are
  capped at 120 chars, and submissions are capped per plugin per day
  (`AIA_PLUGIN_TASKS_PER_DAY`, default 50). Quotas, the kill switch and
  HITL pauses inside a submitted tree stay exactly where they were.
- **mcp-bridge v1.1 (free) — stdio transport.** Local MCP servers join the
  party: a `command` entry (`args`, optional `env`) spawns the server
  process and speaks newline-delimited JSON-RPC over stdin/stdout — no
  port, no listening socket, nothing to expose. Spawned WITHOUT a shell
  (argv list), inheriting only PATH/HOME/LANG/TMPDIR plus the
  admin-declared env mapping; the process is reused across calls, a
  crashed process respawns on the next call, stderr is drained into a
  ring buffer and surfaced in error messages so a dead server says WHY.
  `url` and `command` are mutually exclusive per entry; the Streamable
  HTTP path is unchanged (regression-tested in the same suite).
- **tarelgo-logs v1.1 (free) — the daily digest.** `log_digest
  {hours, min_level, tag, max_chars, max_lines, title}` composes a
  compact human-readable digest of the last N hours -> `{logs.digest}`:
  window, counts by level, top tags and the latest notable (warn/error)
  lines, size-capped for a chat message. Pair it with the kernel's
  `discourse_post_reply` in a scheduled patrol tree and the pride posts
  its own daily report to Discourse — zero network inside the plugin,
  publishing rides the kernel's Gate AI connect with its idempotency and
  HITL guards.
- Tests: `tests/test_local_v045.py` — 46 checks, ALL GREEN: the real
  subprocess walk of the stdio transport (ping/tools/call, process reuse,
  respawn after death, honest spawn failures, url+command conflicts), the
  Streamable HTTP regression stub, the full Plugin API 1.3 contract
  (denials, unknown/paused agents, invalid trees, REAL task rows, runs
  through the real runner, the per-plugin daily cap), the end-to-end
  chain hook -> runner -> plugin action (a submitted tree writes a
  tarelgo-logs record), and the digest window/filter/cap/tree-render
  matrix. Historical suites synced (version line, Plugin API 1.3).

### Changed

- README: the bundled plugin map reflects mcp-bridge v1.1 (stdio) and
  tarelgo-logs v1.1 (digest); docs/PLUGIN_API.md documents the 1.3
  surface and its trust model.

## [0.4.4] — 2026-12-12

### Added

- **net-doctor plugin (free) — the network doctor.** Diagnostics built for
  patrol tasks: `net_probe` (DNS + TCP + TLS handshake per watched host,
  certificate expiry days), `net_dns_check` (system resolver vs public
  resolvers 1.1.1.1/8.8.8.8 via a hand-rolled UDP A-query — catches a
  poisoned or misconfigured VPS resolver), `llm_ping` (liveness of Gemini /
  Groq / OpenRouter / OpenAI / Anthropic or any admin endpoint; without a
  key a 401 still proves the link, with keys a real 200 is required) and
  `net_report` (all of it in one compact `{report.text}`). Hosts are
  admin-configured; tree params can only pick a subset by name. Stdlib +
  httpx, no new dependencies, no background threads.
- **tarelgo-logs plugin (free) — TarelGo Logs.** Extended structured
  logging for the pride and the ecosystem: `log_event` / `log_mark` append
  JSONL records (ts, level, tag, agent, run_id, message, `{text}`
  interpolated) into a rotated file inside the kernel-jailed data dir
  (`events.jsonl` -> `events.N.jsonl`, size-capped); `log_tail` and
  `log_stats` read events back into `{logs.text}` / `{logs.stats}` for
  NEURO summaries or Telegram alerts. Level filtering (debug while
  testing, info in production), optional echo into the event bell,
  greppable on the VPS with plain jq/grep. No network, no secrets.
- Tests: `tests/test_local_v044.py` — 48 checks, ALL GREEN: TCP/TLS probes
  against a real self-signed openssl endpoint (cert-expiry parsing), a
  stub UDP DNS server for the cross-check (match + poisoning detection),
  stub LLM endpoints for the honest 401/auth-failed semantics, log
  write/tail/stats/rotation, escapes and clean-refusal paths, and an
  end-to-end mark -> tail tree through the real dispatcher. Historical
  suites synced (version line, 9 bundled manifests).

### Changed

- README: the bundled plugin map now lists nine plugins with the v0.4.4
  additions and their actions.

## [0.4.3] — 2026-12-12

### Added

- **mcp-bridge plugin (free) — "MCP native" becomes true.** Connects any
  Model Context Protocol server over Streamable HTTP: `mcp_ping`,
  `mcp_tools`, `mcp_call`. Sessions cached per server with one automatic
  re-initialize on an expired `Mcp-Session-Id` (HTTP 404), responses parsed
  both as JSON and SSE; tool results land in run variables (`{mcp.text}`,
  `{mcp.content}`, `{mcp.structured}`) for later tree nodes. Servers are
  admin-configured in the Fernet-encrypted `servers_json` secret; trees
  reference them by name only, public hosts must use https, redirects are
  not followed. The kernel stayed untouched — Plugin API 1.2 surface only.
- **text-guard plugin (free) — the pride's immune system.** A local,
  zero-network pre-publication filter: banned words (unicode whole-word,
  Cyrillic included), banned domains (subdomains included), custom regexes,
  links policy, CAPS-ratio ("shouting") and length caps. `mode: block`
  fails the run loudly, `mode: flag` passes with a FLAGGED verdict for the
  HITL queue. Verdict + `{guard.masked_text}` (words -> `***`, banned links
  -> `[link removed]`) land in run variables; bulk lists via
  `data/plugins/text-guard/rules.json`.
- **searxng-search plugin (free) — the pride's eyes.** Web research through
  the admin's self-hosted SearXNG (JSON API, no vendor keys): normalized
  results in `{search.results}`, an LLM-ready numbered list in
  `{search.text}`. Live hints for the two classic setup mistakes (JSON
  format disabled in settings.yml; limiter 403) and optional HTTP basic
  auth via a secret.
- **files-io plugin (free) — the pride's scratchpad.** `files_write`
  (append supported) / `files_read` / `files_list` over UTF-8 text inside
  the kernel-jailed `data/plugins/files-io/` sandbox: `..` traversal,
  absolute paths and any escape outside the base are rejected; no network,
  no deletion.
- `CHANGELOG.md` now ships in the repository root (this file).

### Changed

- **README rewritten for The Pride** — the quick start and the feature map
  use the v0.4.2 page names (Tasks / Pride / Patrol / Chat) and roles
  (Prime / Hunter / Advisor); the action list now names all kernel and
  bundled-plugin actions of v0.4.3; the glossary defines The Pride and MCP.
- `docs/PLUGIN_API.md` — the stale "plugin template (coming in v0.3.2)"
  promise replaced with the bundled reference set (mcp-bridge, text-guard,
  searxng-search, files-io join the transports).
- Plugin READMEs for the four new plugins document actions, config,
  secrets, permissions and worked tree examples.

### Technical

- **Kernel untouched** except the version string: the whole feature set
  rides on Plugin API 1.2 (manifest actions, ctx.http/secret/config/
  data_path, worker-pool timeouts). Plugin actions store structured results
  into the run context `vars` — the documented template namespace — no
  interpreter changes.
- No new dependencies: httpx + stdlib only (requirements.txt header updated).
- Regression: new unit suite `tests/test_local_v043.py` (74 checks: MCP
  stub server over JSON and SSE incl. session-retry and degraded-free
  config errors; text-guard rule engine incl. Cyrillic and rules.json;
  SearXNG stubs incl. HTML/403 hints; sandbox escape attempts; end-to-end
  trees through the real dispatcher). All previous suites (v0.3.3 … v0.4.2,
  plugins, transports) kept green.

## [0.4.2] — 2026-12-12

### Fixed

- **Gemini timeouts** — the LLM call timeout is now `LLM_TIMEOUT_SEC`
  (default **120 s**, was a hard 60 s): `gemini-flash-latest` regularly
  thinks for over a minute and healthy completions were dying with
  *"The read operation timed out"*. Editable at runtime on the Settings
  page (10–600 s), no restart needed.
- **OpenRouter default model** — `meta-llama/llama-3.3-70b-instruct:free`
  is no longer served (404 since Nov 2026). The default moved to a Google
  free-tier model OpenRouter actually serves:
  `google/gemma-4-31b-it:free`. The model id is editable on the Settings
  page per provider (kv override wins over `.env`, live immediately).

### Added

- **AI safety: idempotency** — every real publish is recorded in a
  `pub_dedup` ledger (hash over `agent_id + topic_id + exact text`);
  posting the same text into the same topic again is skipped with
  `ok: true` and detail *"Skipped duplicate"* — a looping tree can no
  longer double-post.
- **AI safety: `max_per_day`** — optional `discourse_post_reply` param;
  after N real posts today the action fails loudly with an event-bell
  warning.
- **AI safety: 429 respect** — on `429 Too Many Requests` the connector
  actions read `Retry-After`, log the pause and wait ONCE (capped by
  `AIA_RETRY_AFTER_MAX_SEC`, default 120 s), then retry; a bigger demand
  fails the action instead of hammering the server.
- **AI safety: action watchdog** — every action runs under a hard
  wall-clock cap (`AIA_ACTION_WATCHDOG_SEC`, default 240 s). A hung action
  fails loudly and the engine moves on; one stuck Gemini can no longer
  freeze the whole pride.
- **"Propose, don't publish" (HITL)** — `discourse_post_reply` accepts
  `require_approval: true`: the action stores the exact draft, drops a
  proposal into the approval queue (the telegram transport announces it
  with the FULL draft) and pauses the run. Only an **Approve** re-runs the
  action — and the SAVED draft goes to Discourse. Reject/expiry publishes
  nothing (silence never approves).
- The runner's FAIL error message now carries the first failing action's
  own detail (watchdog, rate limit, refusal) instead of the generic
  "tree evaluated to FAIL".

### Changed

- **The Pride** — the herd grew up into an intentional family. Menu:
  **Tasks** (was Templates), **Pride** (was Registry), **Patrol** (was
  Watch), **Chat** (was Chat NEURO); Dashboard sits at the very bottom
  under Settings. Every visible "herd" is now a "pride", the **BREED**
  column became **ROLE**, and role badges carry hover hints:
  AIA → *Prime (Manager)*, AIKI → *Hunter (Worker)*, NEURO →
  *Advisor (Thinker)*.
- **Clone with a name** — the Clone button opens a popover with a name
  field, so the twin is born with its real name (secrets stay per-agent:
  the Gate AI key is not copied).
- **LLM settings in the panel** — a new *LLM providers* card on the
  Settings page: per-provider model + API key (Fernet-encrypted at rest,
  shown masked, "remove" checkbox) and the shared timeout. Overrides live
  in the kv store and win over `.env` without a restart.
- **telegram-approval plugin 1.1.1** — pending proposals are announced
  with up to 1500 characters of the draft (was 300), pride wording.
- `/health` reports `"pride"` (the old `"herd"` key stays for
  compatibility).

### Technical

- Light, non-breaking DB migration: `pub_dedup` table + hash/day indexes
  (pre-0.4.2 databases are upgraded in place on first start).
- Regression: unit suite `tests/test_local_v042.py` (Settings overrides,
  dedup, rate limit, Retry-After policy, watchdog, interpreter rerun) and
  a wire-level bugrepro against a Gate AI stub — 429 → Retry-After → 200
  cycle, idempotency skip with zero HTTP calls, propose → approve →
  posted / propose → reject → nothing, watchdog abandonment. All previous
  suites (v0.3.3 … v0.4.1) kept green.

## [0.4.1] — 2026-12-11

### Added

- **Read-Think-Write loop** — two first-class Ecosystem Connector actions:
  `discourse_read_topic` (fetches the topic through Gate AI, strips the
  HTML and puts the clean post text into `{read_text}`; the raw JSON
  stays in `{response.*}`) and `discourse_post_reply` (publishes the
  reply: the JSON body `{"topic_id": <int>, "raw": <text>}`, the
  `Content-Type: application/json` header and the agent identity headers
  are built automatically — no keys hardcoded in trees).
- **Per-agent Gate AI key** — a *Gate AI agent key* field on the agent
  card in Registry: Fernet-encrypted at rest, shown masked, typed anew to
  rotate, never exported to YAML. The connector actions send it as
  `X-Agent-Key`; the username is derived from the agent name
  (`aia_scribe_15`) or passed via `params.username`. A publish attempt
  without any key fails loudly with a pointer to the agent card.
- **`{llm_output}` placeholder** — a second name for the `generate_text`
  draft, alongside `{text}`.
- **Array awareness** — numeric indices (`{response.topic_list.topics.0.id}`)
  are documented and verified in templates *and* in the `store` action
  (the stored value keeps its type, so it renders back as `15`).
- Guard integration: a `discourse_post_reply` counts as a publish for the
  `posted_today` fact — the "one human action per day" XOR patterns see it.

### Changed

- **Slim Connects table** — the Auth, Key and Whitelist columns moved out
  of the main view into the edit form; a hover tooltip on the target cell
  keeps a summary. The table fits again.
- **Used by badges** — dependencies render as horizontal badges in a
  single cell (first six, then a "+N more" chip whose tooltip lists the
  rest), so a connect bound to many agents no longer stretches its row
  vertically.

### Technical

- Light, non-breaking DB migration: `agents.gate_key TEXT DEFAULT ''`
  (pre-0.4.1 databases are upgraded in place on first start).
- Regression: 62/62 checks against a route-aware Gate AI stub and a fake
  LLM (no external calls), including the full five-action loop executed
  through the real runner; unit suite `tests/test_local_v041.py` added.

## [0.4.0] — 2026-12-11

### Added

- **TarelGo Ecosystem Connector** — a new connect *Service type*:
  **TarelGo Gate AI Proxy** (`tarelgo_gate`). Instead of a raw host/port,
  the connect holds one public **Base URL** of your Gate AI gateway
  (e.g. `https://gateway.example.com/api/proxy`). AIA talks to the
  gateway, the gateway reaches the inner service (Discourse in Docker,
  Referral, Shortener) and adds the inner `Host` / `Api-Key` headers
  itself — AIA never needs local ports, Host overrides or inner
  topology knowledge.
- **Shared service token** — new `AIA_SERVICE_TOKEN` environment
  variable. Gate AI connects always authenticate as bearer; when no
  per-connect key is stored, the engine automatically sends
  `Authorization: Bearer <AIA_SERVICE_TOKEN>` (an explicitly stored key
  wins). The connection Test shows the source:
  `[Authorization: Bearer] (AIA_SERVICE_TOKEN)`.
- Custom headers pass through untouched: `X-Agent-Key`,
  `X-Agent-Username` and `{variable}` macros rendered from the run
  context (saved earlier via `store`) reach the wire exactly as written.
- **Sortable tables** — every list section (Connects, Templates,
  Registry, Watch, Journal, Events, Plugins, Cleanup trash) sorts by its
  column headers; clicking the same header flips the direction. Sorting
  is server-side on a whitelist of keys (no injection surface).
- **Default ordering: newest created first** everywhere, with an
  `id DESC` tie-break (SQLite `datetime('now')` has one-second
  resolution, so rows created in the same second stay in true order).
- **Multi-select & bulk delete** — checkboxes, select-all, a live
  counter and a confirm step on Connects, Templates, Registry (agents)
  and Events (Events deletes hard: it is a log, not a queue). Bulk
  delete is reference-aware: in-use connects are skipped and reported,
  the rest move to the trash.
- **Used by column** on Connects — links to every referencing element
  (AIKI bindings, templates and tasks); templates show their tasks the
  same way. A refused delete (single or bulk) explains itself with those
  links, so mass cleanup no longer means hunting references by hand.
- **Live server clock** under the logo — UTC, the exact clock every
  event, journal and run timestamp is written with (`datetime('now')`).
  The version label moved to the footer.
- **Responsive sidebar** — below 1100 px the menu collapses to
  first-letter chips (Co / Te / Re / …) and the logo collapses to the
  brand mark (`mark-32.png`, byte-identical to the icon inside
  `favicon.ico`). Fixes menu items disappearing on narrow windows.

### Changed

- **Dashboard** is now the last sidebar item (before Log out); the logo
  block at the top links to the Dashboard.
- URL assembly hardening: joining the connect base with an action URL
  can no longer produce double slashes; default ports 80/443 are no
  longer appended (custom ports are kept).
- Topbar and layout polish: buttons are no longer clipped (STOP ALL
  fits completely), breadcrumbs ellipsize, filter headings align with
  buttons, wide tables scroll on narrow screens, Log out stays on one
  line.

### Technical

- Light, non-breaking DB migration: `endpoints.service_type TEXT
  DEFAULT 'generic'` — existing connects keep working as `generic`.
- New files: `aia/web/deps.py`, `aia/web/static/mark-32.png`,
  `aia/web/templates/_ui.html`.
- Regression: 70/70 checks (against Gate AI and Discourse stubs — no
  external calls), plus all previous suites green.

## [0.3.6] — 2026-12-10

### Added

- **Internal networks escape hatch** — per-connect *Network type*:
  `public` (strict: own host + domain whitelist) or `internal`
  (additionally allows loopback/private targets on purpose:
  `localhost`, `*.local`, `127.0.0.1`, `::1`, `10.0.0.0/8`,
  `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`) without
  whitelisting every IP. Server-wide kill switch:
  `AIA_ALLOW_INTERNAL_NETWORKS=0`.
- **Clear Quarantine** button (Registry card + agent page) — releases
  the AIKI *and* resets the new persistent `agents.fail_count` counter;
  the event lands in Events and the audit log.
- **Auto-quarantine controls** — a runtime Settings toggle and the
  `AIA_AUTO_QUARANTINE=0` env switch; threshold configurable via
  `AIA_FAIL_STREAK` (default 3).
- **Host header override** per connect (`endpoints.host_header`) for
  name-based vhosts (Discourse strictly checks `Host:`); applied in
  every HTTP action and in the connection Test, which now flashes
  `[Host: …]`. Priority: action header > connect override > automatic.

### Fixed

- A connect aimed at `127.0.0.1` is no longer rejected by the domain
  whitelist: **the connect's own host is always allowed** (empty
  whitelists keep working for old connects).
- Relative action URLs (`/latest.json`) are joined with the connect base
  with normalization (no `//`), consistently across `http_call`,
  `visit_read`, `check_replies`, `post`, `comment`, `like`; a connect
  path without a leading slash no longer produces broken URLs like
  `http://host:8800api`.

## [0.3.5] — 2026-12-10

### Added

- **"Keep me signed in"** on the login form — the admin session extends
  to `AIA_SESSION_REMEMBER_DAYS` (default 30 days, survives browser
  restarts); `0` hides the checkbox and restores short sessions. Sliding
  refresh honors the per-session TTL; `login.remember` is written to the
  audit log.
- **Plugin API 1.2** — an optional `tip:` (up to 300 characters) per
  config key in `plugin.yaml`, rendered as a hover tooltip next to the
  field on the Plugins page.

### Changed

- All bundled and companion plugins bumped to 1.1.0 with
  `api: ">=1.2"`; 61/61 plugin config fields documented with tips;
  `example-hello` became the living API 1.2 reference (declares and
  reads a config key).

## [0.3.4] — 2026-12-10

### Added

- **Run-context templating** — every action's params are rendered before
  execution: `{text}`, `{read_text}`, `{response.field.sub}` (last HTTP
  response, JSON-parsed), `{response.raw}`, `{status_code}`, and any
  variable saved by the new `store` action. Variables survive HITL
  pauses. Unknown placeholders stay visible instead of silently
  becoming empty strings.
- **Dynamic headers in `http_call`** (`Authorization: Bearer {my_key}`,
  `X-Ref: {response.agent.id}`), still locked to the connect whitelist.
- **Execution fuses** — `AIA_TREE_MAX_ACTIONS` (default 30) fails a
  looping run loudly before burning connect quota; `AIA_TREE_MAX_DEPTH`
  (default 3, hard cap 5).
- **Telegram setup wizard** — paste the BotFather token, press Start in
  the bot: the wizard captures `chat_id` / allowed users via getUpdates
  and writes them into the plugin config. No curl, no terminal.
- Real `favicon.ico`; one-click template autofill in the agent task
  form.

## [0.3.3] — 2026-12-10

### Added

- Per-connect **protocol** (`http` / `https`); the connection Test sends
  the same protocol and credentials as real scheduled runs.
- Tooltips on panel form fields (respect the "Enable tooltips" toggle).

### Fixed

- The connection **Test** button now sends the connect's authorization —
  previously it probed anonymously and showed false failures for
  endpoints that require auth.

## [0.3.2]

### Fixed

- **All panel POST forms** (connects, agents, bindings, plugins, chat)
  saved empty with `Label required`: the CSRF guard consumed the request
  body via `request.stream()`, and Starlette 1.x does not replay a
  consumed stream to the endpoint. The guard now shares the parsed form
  through `request.state.form`; one central fix repairs all 20 POST
  handlers, compatible with old and new Starlette.

## [0.3.1]

### Added

- **Bundled transport plugins**: `telegram-approval` (long polling, no
  webhook) and `discord-approval` (REST polling, no gateway) — HITL
  verdicts from chat (`approve 12` / `!aia approve 12`, allowlist-based,
  every verdict attributed to its chat user in the journal) plus
  `telegram_send` / `discord_send` tree actions.

## [0.3.0]

### Added

- **Plugin system** (Plugin API 1.1): manifest-driven (`plugin.yaml`),
  capability-scoped permissions (network / secrets / fs / config /
  approvals), hooks with hard timeouts and a *degraded* flag — a hung or
  crashing plugin can never take the kernel down.
- **Human-in-the-loop**: the `wait_approval` action pauses a run (status
  `waiting`), the interpreter stack is serialized into the run row, and
  a human verdict (panel or chat transport) resumes the tree exactly
  where it stopped. Verdict application is serialized; an unanswered
  approval expires as **REJECT** — silence never approves an action.
