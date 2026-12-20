---
name: send-telegram-notification
description: Send a Telegram notification with HITL buttons — the pride's base control channel.
category: top10
---

# send-telegram-notification

Notifies the owner in Telegram: an event, a report, or an approval card. HITL verdicts can be pressed right in the chat.

## When to call

Any "look and decide" moment: a post pending approval, a red CI, a strange lead. The pride's base control channel.

## Trail flow (steps)

1. The event is already in the run context (fact, {text}, {read_text}).
2. notify_send with channel=telegram — a short card of what happened.
3. For decisions — wait_approval: the card arrives in the same chat via the approve transport.
4. notify_send with the verdict — the human sees the decision applied.

## HITL

wait_approval creates a card in the kernel; the transport announces it in Telegram, and the verdict is attributed as telegram:<user_id>. Silence = REJECT.

## AIA wiring (real actions)

- notify_send / notify_status (notify-hub) — a queue with retries
- wait_approval — the HITL card (kernel)
- tl_send (telegram-link) — a direct bot message; /stop /go /squads — pride levers from the chat
- wa_send / max_send — the same card in WhatsApp/MAX, if they are connected

---
*tarelgo:composer:v3 — the TarelGo AIA skill catalog: kebab-case names, wired
only to existing kernel and enabled-plugin actions.*
