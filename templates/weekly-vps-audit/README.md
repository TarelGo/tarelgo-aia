# Weekly VPS Audit

**net-doctor sweep + 7-day log digest + plugin supply-chain state -> NEURO audit note -> Telegram, every Monday.**
The pack watches itself: network, LLM endpoints, disk, the week's warnings and the plugin fingerprints — compressed into green / attention / one action.

## Install (one command)

```bash
python3 scripts/template-install.py weekly-vps-audit \
    --url http://127.0.0.1:8000/<your-hidden-admin-path> \
    --passphrase '<panel-passphrase>'
```

## Setup (2 minutes)

1. Enable **net-doctor**, **tarelgo-logs**, **plugin-supply-chain-guard**, **text-guard**, **notify-hub**. Put your Telegram channel into notify-hub's `channels_json`.
2. Bind the `Weekly audit` task in **Patrol**: Mondays `08:00-09:00`, 1 run/day.
3. Monday morning: the audit note arrives. "Attention: nothing this week" is a valid, honest answer.

## Files

| File | What it is |
|---|---|
| `template.yaml` | the panel-importable agent (`VPS Auditor`, breed NEURO) |
| `trail.json` | the bare tree |

## Extensions

- Add `evidence_size` (compliance-evidence-chain) to keep an eye on the audit-journal footprint; its output lands in the run journal — read it there.
- Add `disk_check` alone as a DAILY task when the box is small — the journal ceiling is the disk.

## Honest notes

- `{supply_report}` resolves from the plugin's facts: pinned/drifted/unpinned/risky counts. First week everything is "unpinned" until you run `supply_repin` after reviewing the fingerprints.
- Fully offline with `LOCAL_LLM_BASE_URL` (Ollama) — audits should not depend on a cloud key.
