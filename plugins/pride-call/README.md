# pride-call — the pride's voice and telephony for TarelGo AIA

**Version:** 1.0.3 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
The adapters give AIKI a *voice* in the messengers and github-bridge gives it *hands*;
**pride-call raises the receiver proudly**: an outbound call with a voice message
is the loudest notification a Trail can fire. And it is a side effect ON A HUMAN,
so the HITL gate and the fuse are built into the code, not merely "recommended
in a README".

| Action | What it does |
| --- | --- |
| `pc_call` | outbound call: text → TwiML `<Say>` (twilio) or `audio_url` → `<Play>`; HITL (execute-on-approve) + a daily limit by default |
| `pc_tts` | speech synthesis into a file: piper-bridge (local, keyless) / ElevenLabs / OpenAI / Yandex SpeechKit |
| `pc_play` | play `audio_url` on a live call (`call_id`) |
| `pc_hangup` | hang up a live call (`call_id`) |
| `pc_status` | calls today vs the limit, the deferred queue, statistics |

## Providers (switched by config keys, the kernel stays untouched)

| Layer | Provider | Secrets | Note |
| --- | --- | --- | --- |
| Telephony | `twilio` (default) | `twilio_account_sid`, `twilio_auth_token` | full adapter: Say/Play/hangup/status |
| Telephony (Russia) | `zadarma` | `zadarma_key`, `zadarma_secret` | RFC signature md5(b64(md5())) in hashlib |
| Telephony | `voximplant` | `voximplant_account_id`, `voximplant_api_key` | template for your scenario/rule |
| Telephony | `sip-webhook` | `sip_webhook_token` (opt.) | a universal POST to your SIP gateway |
| TTS | `piper-bridge` | — | local bridge `python main.py serve-tts`, LAN url back |
| TTS | `elevenlabs` | `elevenlabs_key` | multilingual v2 |
| TTS | `openai` | `pridecall_openai_key` | gpt-4o-mini-tts |
| TTS (Russia) | `yandex-speechkit` | `yandex_speechkit_api_key`, `yandex_folder_id` | filipp/oksana and more |

China adapters (Alibaba Cloud Voice, Tencent Cloud Call) follow the same scheme:
one adapter function in `main.py`, the kernel stays untouched.

## Security — a call is HITL by default

- **HITL**: `pc_hitl_calls=true` (default) — `pc_call` defers into a kernel
  approval; the `tarelgo-pridecall-hitl` thread dials only after "approve";
  silence before the TTL is a REJECT. The button can be pressed from MAX/WhatsApp/WeChat —
  **telephony asks, the messengers confirm**.
- **Fuse**: `pc_daily_call_limit` (default 10) — an agent that misunderstood
  its task must not robo-dial the whole city; the count lives in
  `data/plugins/pride-call/calls.json` per UTC day, `0` = the limit is off
  (with a warning in the log).
- **Privacy**: numbers are masked in the audit (`+79•••4567`), the message text
  is clipped to 120 chars in the approval card.
- Every call is audited in `data/plugins/pride-call/audit.jsonl`, events go on
  the bus `custom.tarelgo.pridecall.*` (call.pending/executed/rejected, tts).

## Installation

1. Copy the folder into the main repo's `plugins/` → **Rescan** → **Enable**.
2. Config: `pc_tel_provider` (twilio out of the box) + its secrets; optionally
   `pc_tts_provider` + secrets; `pc_caller_id` — your line's number.
3. Piper bridge (optional, for local TTS): `pip install -r
   requirements-bridge.txt && python main.py serve-tts` (127.0.0.1:8796).
4. For `sip-webhook` set `pc_sip_webhook_url` and add the host to
   `permissions.network` in plugin.yaml.

## Example Trail

See `examples/trail.pride-call.json`:

```
pc_status → wait_approval (card in MAX) → pc_call (hitl=true) → pc_status
```

## Tests

`python -m pytest tests/ -q` — 24 tests, fully offline (a fake kernel context
+ mocked HTTP): the fuse, HITL approve/reject/TTL, all four telephony
adapters (twilio TwiML, voximplant, the zadarma signature, sip-webhook),
the four TTS adapters, phone masking, play/hangup/status.

## Status

- v1.0.0, Plugin API 2.x, `on_failure: fail-closed`, `default_on: false`.
- twilio is the full adapter; voximplant/zadarma/sip-webhook are working
  templates that need scenario setup in your account (the response card
  says so honestly).
- On the roadmap: inbound calls through the ingest door, spoken replies (STT),
  China adapters, a link with Courier ("call me when an email is on fire").
