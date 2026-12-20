# Maintainers — ownership, the co-maintainer ladder, and the call

Bus factor is a real risk for a single-maintainer project. This file is
the honest plan: who owns what, how a contributor becomes a
co-maintainer, and what rights come with it. The README-facing summary
lives in [CONTRIBUTING.md](../CONTRIBUTING.md); the machine-readable
mapping lives in [`.github/CODEOWNERS`](../.github/CODEOWNERS).

## Ownership map (kernel 1.3.3)

| Path | Owner | Notes |
|---|---|---|
| `aia/` (the kernel) | @TarelGo | the only paths where a co-maintainer must first pass probation |
| `aia/plugins/sandbox.py`, `sandbox_host.py` | @TarelGo | the security-critical sandbox mechanism (1.3.3) |
| `tests/`, `.github/workflows/`, `docker-compose.test.yml` | @TarelGo | the gates; co-maintainers MAY add tests freely |
| `plugins/temple/`, `tarelgo-logs/`, `null1-core/` | @TarelGo | memory & identity family |
| `plugins/security-*`, `resource-limiter`, guards | @TarelGo | security & observability family |
| `plugins/tarelgo-hub/`, `webhook-hub`, `notify-hub` | @TarelGo | federation family |
| every other `plugins/<name>/` | @TarelGo | see CODEOWNERS for the full category mapping |

## How to become a co-maintainer (the ladder)

1. **Start with `good first issue` / documentation / tests** — zero risk
   paths, review is fast.
2. **Earn the track record**: **5+ accepted PRs** across at least two
   plugin families, including **one security-relevant review or fix**
   (a guard, the audit, the limiter — anything the fail-closed gate
   covers).
3. **Show kernel knowledge**: explain in a discussion (or in a PR
   description) how the kernel survives a plugin crash, what the hook
   chain guarantees, and why the sandbox is fail-closed. The maintainer
   signs off in the issue.
4. **Co-maintainer rights (probation = 3 months)**:
   - `write` on `plugins/` (merge plugin PRs without the maintainer);
   - `review` on every PR touching your category (CODEOWNERS requests
     you automatically);
   - the kernel (`aia/`) stays **review-only** until the probation is
     over and one release wave ships without your review needing a
     rework.
5. **Full core co-maintenance**: after probation, two existing
   maintainers approve, and the sandbox/limiter/federation mechanisms
   are among the things you have already reviewed once.

## The call to post

Open an issue titled **"Find a co-maintainer for core"** with the label
`help wanted`. The ready-to-paste body:

---

**The situation, stated honestly.** The whole core (`aia/`, ~9k lines)
and 72 bundled plugins currently have exactly one maintainer. Review
latency spikes during release waves, and the bus factor is 1 — if the
maintainer disappears, the project stalls. This issue exists to fix that
before it becomes urgent.

**What a co-maintainer gets:** write access to `plugins/` from day one
(after probation), review rights in their category, a public credit in
each release, and a direct path to core co-maintenance.

**What is expected:** the ladder above — 5+ accepted PRs, one
security-relevant review, a demonstrated understanding of the kernel's
crash-isolation guarantees (hook chain, degraded state, the fail-closed
sandbox of kernel 1.3.3), a probation of 3 months.

**Good entry tasks (also `good first issue`):**
- extend the null1-core budget tests (a cost-per-month reset edge case);
- add one sandbox jail test (a plugin reading another plugin's data dir);
- write the federation `unavailable` panel-state screenshot into the
  docs;
- review one transport plugin against the manifest contract
  (`PLUGIN_API.md` §6).

**How to apply:** comment with your track record (linked PRs), the
category you want to own, and one concrete improvement you would make in
the first month. The maintainer answers within a week.

---

## Review discipline

- Every PR automatically requests the right reviewer via CODEOWNERS.
- Security-relevant paths (sandbox, guards, limiter, fail-closed gate)
  require the kernel owner's approval — no exceptions during probation.
- Releases require the fail-closed gate green: `python3
  tests/test_fail_closed.py` prints "ALL GUARANTEES HOLD" — a red gate
  blocks the release, always.
