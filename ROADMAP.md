# Roadmap

**Feature freeze: no new plugins until 20 live users.** The next work is
templates, Ollama/offline and feedback — not the 63rd plugin.

## Now

| Item | Status |
|---|---|
| Template library (6 one-command Trails) | shipped — [templates/](templates/README.md) |
| Ollama / offline mode (`LOCAL_LLM_BASE_URL`, local first in the OR-chain) | shipped |
| Nest port mode (domain-free access, SSH tunnels) | shipped |
| Feature freeze on new plugins | **in force** |

## Next (after the first 20 live users)

1. **Feedback wave** — real users first: what breaks, what is unclear, what the templates are missing.
2. **Federation in production** (currently: built, tested, not offered as a default path).
3. **Sandbox isolation for plugins** — plugins run in-process today (hooks on worker pools with hard timeouts); an OS-level sandbox runner is the honest next step for hostile plugin packs.
4. **Multi-tenancy inside one instance** — only when Nest tenants ask for it.

## Honest limits (kept on purpose)

- No new plugins during the freeze — even good ideas. They become templates or roadmap entries.
- Security audits: none yet — see [SECURITY.md](SECURITY.md).
- The monetization boundary is documented in the main repo's [OPEN_CORE.md](https://github.com/TarelGo/tarelgo-aia/blob/main/OPEN_CORE.md).
