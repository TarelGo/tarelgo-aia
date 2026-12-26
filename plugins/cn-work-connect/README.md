# cn-work-connect

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

China's three corporate suites behind one hardened AIA bridge — the
China-work edition of the integrations wave.

## Providers

| Suite | Secret | Flow |
|---|---|---|
| WeCom (WeChat Work) | `wecom_creds` — JSON `{corp_id, corp_secret, agent_id}` | `gettoken` (cached) → `cgi-bin/message/send` (touser / toparty / totag) |
| DingTalk | `dingtalk_creds` — JSON `{app_key, app_secret, agent_id}` | `gettoken` (cached) → `topapi/message/corpconversation/asyncsend_v2` (userid) |
| Feishu / Lark | `feishu_creds` — JSON `{app_id, app_secret}` | `tenant_access_token/internal` (cached) → `open-apis/im/v1/messages?receive_id_type=...` |

## Actions

- `cn_providers` — the catalog + the exact secret format → `cnwork.providers`
- `cn_test` — the token fetch IS the ping (auth check only)
- `cn_call` — generic bridge: `{provider, method, path, params, data}`; vendor `errcode` / `code` failures surface as action failures → `cnwork.result`
- `cn_send_message` — pre-mapped text send per suite → `cnwork.message_id` (msgid / task_id / message_id)

## Tree example

```json
{"act": "cn_send_message",
 "params": {"provider": "wecom", "text": "Deploy finished",
            "touser": "zhangsan|lisi"}}
```

## Security

- https only on the fixed vendor hosts (qyapi.weixin.qq.com,
  oapi.dingtalk.com, open.feishu.cn);
- access tokens cached in-process only, keyed by a secret-free
  fingerprint, expiring 60 s early, never logged or echoed;
- secrets live in the Fernet store, decrypted only at call time;
- paths allowlisted (no `..`/`%`), bodies capped at 64 KB, answers at
  20 KB; vendor error envelopes (`errcode != 0`, Feishu `code != 0`)
  fail the action instead of hiding inside `ok`;
- refusals audited as `custom.cnwork.refused`.
