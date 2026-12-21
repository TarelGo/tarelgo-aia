# Spec: whatsapp-adapter (P0)

> Original customer spec (unchanged). Implementation — `plugins/whatsapp-adapter/`.

Goal: let AIKI agents send messages and request HITL approval in WhatsApp
via the official Cloud API.

Stack and dependencies: Python, waba-sdk (async SDK for the Cloud API) or
httpx + own models; FastAPI for the webhook.

Authorization: waba_access_token (permanent system-user token),
WABA_NUMBER_ID, WABA_API_VERSION (default v21.0).

Webhook: a GET request with hub.mode, hub.verify_token, hub.challenge.
On token match, return hub.challenge with status 200.

Sending messages:

- Text, images, documents.
- Interactive buttons: up to 3 buttons, button title up to 20 chars, id up to 256.
- Lists: up to 10 sections of 10 rows each, 10 rows in total.
- Templates: required for proactive messages outside the 24-hour window.

Handling responses: the webhook delivers button_reply with id and title;
the plugin returns approve / reject / custom:<id> to the kernel.

HITL integration: the kernel's hitl.request action forms the request, the
adapter sends the buttons, waits for button_reply, resumes the Trail.

Limits and security:

- 429 — respect Retry-After, exponential backoff.
- Secrets — only in the secrets store, never in logs.
- Validate incoming webhooks against Meta's signature (when enabled).

Testing: Meta's free test number (+1 555…) and the sandbox; a temporary
token for a quick start, a permanent one for production.

Deliverables: plugin.yaml, main.py (FastAPI router + sending), tests for the
webhook and buttons, a Trail example hitl.whatsapp.

## Deliberate deviations of the implementation from the spec

- Webhook GET verification requires returning `hub.challenge` as the response
  body — the kernel's ingest door answers JSON only. Therefore `main.py` is
  dual-mode: the kernel imports the module as a plugin, while
  `python main.py serve` brings up a FastAPI bridge (echo verification +
  forward into the ingest door).
- `ctx.http` does not expose response headers, so `Retry-After` is unavailable
  — instead there is an exponential ladder of 1/2/4/8 s.
- The Cloud API does not expose chat history — `wa_chat_read` returns the
  adapter's cache of inbound messages.
