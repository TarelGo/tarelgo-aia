# Changelog — cn-work-connect

## 1.0.0 — 2026-12-27

Initial release: WeCom (WeChat Work), DingTalk and Feishu / Lark behind
one hardened bridge (cn_providers / cn_test / cn_call / cn_send_message).
Access tokens cached in-process with early expiry; vendor errcode/code
envelopes surfaced as failures; refusals audited as custom.cnwork.refused.
