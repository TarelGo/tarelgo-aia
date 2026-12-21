# wechat-adapter — WeChat Official Account transport for TarelGo AIA

**Version:** 1.0.1 · **License:** MIT · **Author:** TarelGo

Free community plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
Thin kernel, thick plugins: this adapter implements the kernel transport
contract without touching the kernel.

| Contract | Action node | What it does |
| --- | --- | --- |
| `message.send` | `wx_send` | 客服 text / msgmenu / template message |
| `hitl.request` | `wx_hitl` | creates a standalone kernel approval and announces it as a msgmenu |
| `chat.read` | `wx_chat_read` | returns cached inbound traffic (WeChat has no history API) |

Run-pausing HITL works out of the box: trees using the kernel's `wait_approval`
with `via="wechat"` are announced automatically and resolved from WeChat.
Verdicts land in the journal as `tarelgo:wechat:<openid>`; silence before the
TTL is a REJECT (kernel fail-safe).

## Permissions

| Permission | Value | Why |
| --- | --- | --- |
| network | `api.weixin.qq.com` | token + 客服 + template API (ctx.http, host-allowlisted) |
| secrets | `wx_appid` | AppID (step 1 of the two-step auth) |
| secrets | `wx_appsecret` | AppSecret -> access_token (TTL 7200 s, cached) |
| secrets | `wx_token` | server-config token for the sha1 signature check |
| fs | true | audit JSONL + inbound cache + menu-id registry |
| approvals | true | `approvals_pending()` polling + `approval_resolve()` |
| ingest | true | receives WeChat XML deliveries on `/ingest/wechat-adapter` |

## Setup

1. Copy the folder into `AIA_PLUGINS_DIR`, press **Rescan**, then **Enable**.
2. Set the secrets: `wx_appid`, `wx_appsecret`, `wx_token`.
3. Set the config: `wx_hitl_openid`, `wx_admin_openids` (empty = nobody
   verdicts — fail-closed).
4. Start the bridge sidecar (the server-config verification is a GET that must
   echo `echostr` as-is, which the kernel ingest door cannot answer):

   ```bash
   pip install -r requirements-bridge.txt
   TARELGO_BRIDGE_WX_TOKEN=<same as wx_token> \
   TARELGO_BRIDGE_INGEST_URL=https://<your-aia-host>/ingest/wechat-adapter?key=<key> \
     python main.py serve --host 127.0.0.1 --port 8078
   ```

5. In the WeChat console (服务器配置) set the URL to
   `https://<bridge-host>/webhook/wechat`, token = `wx_token`, plain mode
   (明文模式). The bridge echoes the GET verification and forwards every XML
   POST to the kernel ingest door.

## Quotas (important — from the spec)

- `access_token` API: 2000 calls/day (200 on test accounts) — the adapter
  caches the token and refreshes it at 90% of its 7200 s TTL;
- 客服 messages: 500 000/day (50 000 on test accounts);
- `errcode 45009` and friends are surfaced as explicit errors and audited;
  HTTP-level 429/5xx get an exponential backoff ladder (1s, 2s, 4s, 8s);
- 客服 messages work only inside the 48h window after the user messaged the
  account; outside it use template messages (pre-configured in the console).

## Security

- fail-closed: bad sha1 signature -> delivery rejected (500, WeChat retries);
- verdicts only from `wx_admin_openids` (menu clicks and text commands);
- the msgmenu registry persists `menu id -> (approval, kind)` for 72 h, so
  verdicts survive restarts; stale clicks are audited and ignored;
- secrets only in the kernel secrets store, never in logs;
- audit lines in `data/plugins/wechat-adapter/audit.jsonl` and events in the
  `custom.tarelgo.wechat.*` namespace (AIA v0.6.0+).

## Testing

```bash
python -m pytest tests/ -q
```

Offline against a fake kernel context: signature, XML parsing, msgmenu
registry, verdict mapping, token cache, quota errcodes.

## Quick start

1. Copy the folder into `plugins/`, **Rescan** → **Enable**.
2. Secrets: `wx_appid`, `wx_appsecret`, `wx_token`.
3. Config: `wx_hitl_openid`, `wx_admin_openids`.
4. Start the bridge: `python main.py serve` (env `TARELGO_BRIDGE_WX_TOKEN`,
   `TARELGO_BRIDGE_INGEST_URL` — the full ingest URL from the Plugins page).
5. In the WeChat console set the URL `https://<host>/webhook/wechat`, plaintext mode (明文).
6. In Trails: `{"act": "wait_approval", "params": {"prompt": "...", "via": "wechat"}}` —
   the menu card arrives in WeChat, a click (EventKey) returns the verdict to the Trail.

## Test account

Test Official Account (up to 100 subscribers): quotas 200/day for the token API
and 50 000/day for 客服 messages. Production requires a verified Chinese
legal entity (Service Account).
