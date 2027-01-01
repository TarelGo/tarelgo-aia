# session-isolation-guard — the cross-session leak detector

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

On a shared instance (several NEURO chats, several AIKI workers, public
ingest doors) the leak shape is **correlation**: content that belonged to
session A resurfacing inside session B's prompt — fingerprinting, probing, a
template pasted across tenants. The guard keeps a bounded rolling index of
content hashes per session (from the kernel's provenance-marked untrusted
chunks and the prompt body) and flags any hash that shows up in a **different**
session.

![session-isolation-guard — plugin card in the admin panel](../../docs/screenshots/plugins/session-isolation-guard.png)

| Action | What it does |
|---|---|
| `session_report` | Current index stats, overlaps found, per-session summary |

## How it detects

- `before_llm_call` hook — the prompt body is hashed in chunks and compared
  against the index of every **other** session.
- Overlaps are marked and emitted as `custom.session.overlap` for the audit
  journal.
- **observe** (default): flag and mark. **isolate**: additionally fail the
  call that carries foreign content. `wait_approval` and approved reruns pass.
- Memory-only, bounded index (256 sessions x 512 hashes, TTL) — nothing
  persistent, nothing to leak itself.

## Permissions

| Permission | Value |
|---|---|
| `network` / `secrets` / `fs` / `ingest` | none — truly nothing persistent |
| hooks | `before_llm_call`, `on_failure: fail-open` |

## Config (Plugins page)

- **mode** — `observe` (default) or `isolate`.
- **min_len** — minimum chunk length to index, chars (default `80`): short
  chunks (greetings, ids) collide naturally.

Ships **default on** (Wave S4 security finale). The detector for the leak
class that per-session filters cannot see.

## Usage

Enable the plugin on the **Plugins** page, grant the secrets,
then call its actions from a run (action surface declared in
`plugin.yaml`):

```text
session_report — The isolation view: sessions tracked, overlap findings of the recent window -> facts.session_report.
```
