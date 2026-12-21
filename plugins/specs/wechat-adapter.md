# Spec: wechat-adapter (P0)

> Original customer spec (unchanged). Implementation — `plugins/wechat-adapter/`.

Goal: let AIKI agents send messages and request approval in WeChat via the
Official Account / Service Account API.

Stack and dependencies: Python, httpx; an XML parser for incoming webhooks.

Authorization: two-step — AppID + AppSecret → access_token (TTL 7200 s),
then access_token is passed as a query parameter in every call.

Webhook: a GET request with echostr — return it as-is for confirmation;
incoming events arrive as XML.

Sending messages:

- Passive reply (within 5 seconds of an incoming message) — text, menu.
- Customer service messages (客服消息) — proactive messages within the
  48-hour window.
- Template messages — for notifications; the template must be pre-configured
  in the console.

Interactivity: menu buttons and msgmenu in customer service (客服) messages;
a menu click arrives as an event with EventKey.

HITL integration: the hitl.request action → the adapter sends a menu/template
→ waits for the click event → returns the verdict to the kernel.

Limits (important):

- access_token — 2000 calls/day (verified accounts; test accounts get 200).
- Customer service messages (客服消息) — 500,000/day (test account — 50,000).
- On exceed — errcode 45009; backoff and quota monitoring are needed.

Testing: a test Official Account with limited quotas (up to 100 followers).
Production requires a verified account (Chinese legal entity).

Deliverables: plugin.yaml, main.py (webhook + sending), tests for XML events
and menus, a Trail example hitl.wechat.

## Deliberate deviations of the implementation from the spec

- GET verification of `echostr` requires returning it as-is — the kernel's
  ingest door answers JSON only, so a FastAPI bridge is brought up
  (`python main.py serve`) that echo-verifies and forwards XML into the ingest
  door with a query signature.
- The "within 5 seconds" passive reply is impossible in the plugin's
  out-of-band architecture (the kernel calls actions asynchronously) — all
  sends go through the customer service (客服) API / templates; the passive
  path is left to the bridge (v1 returns `success`).
- A msgmenu item id is an integer, so the `id → (approval, verdict)` registry
  is persisted in `menu_map.json` (72 h) and clicks on EventKey are resolved
  through it; it duplicates the text commands `approve N` / `reject N`.
