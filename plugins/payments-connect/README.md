# payments-connect

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Six payment providers behind one hardened AIA bridge — the payments
edition of the user-ordered integrations wave.

## Providers

| Provider | Auth | Notes |
|---|---|---|
| Stripe | `stripe_token` — private secret key (Bearer) | form-encoded bodies, nested params flattened (`metadata[order_id]`) |
| PayPal REST | `paypal_creds` — JSON `{client_id, client_secret, env}` | OAuth2 client-credentials token cached in-process, expires 60 s early; `env: live` or `sandbox` |
| ЮKassa | `yookassa_creds` — JSON `{shop_id, secret_key}` | HTTP basic, `Idempotence-Key` on every write |
| Razorpay | `razorpay_creds` — JSON `{key_id, key_secret}` | HTTP basic |
| CloudPayments | `cloudpayments_creds` — JSON `{public_id, api_secret}` | HTTP basic |
| Alipay | `alipay_creds` — JSON `{app_id, private_key, gateway?}` | **RSA2**: SHA256withRSA over the sorted params, implemented with the Python standard library (`pow` + PKCS#1 v1.5); PKCS#1 and PKCS#8 PEM keys accepted; gateway must be https under alipay.com / alipaydev.com |

## Actions

- `pay_providers` — the catalog + the exact secret format per provider → `payments.providers`
- `pay_test` — cheap authenticated ping (balance / token / find), no money movement
- `pay_call` — generic bridge: `{provider, method, path, params, data}` → `payments.result`
- `pay_create_payment` — pre-mapped create: Stripe payment intents, PayPal checkout orders, YooKassa payments, Razorpay orders, CloudPayments card charge, Alipay trade.create → `payments.payment_id`
- `pay_get_payment` — pre-mapped status fetch per provider

## Tree example

```json
{"act": "pay_create_payment",
 "params": {"provider": "yookassa",
            "data": {"value": "1490.00", "currency": "RUB",
                     "description": "TarelGo AIA monthly", "capture": true}}}
```

## Security

- https only; the Alipay gateway is additionally pinned to the
  `alipay.com` / `alipaydev.com` zones;
- secrets live in the Fernet store and are decrypted only at call time;
  they never appear in details, logs or events;
- the PayPal access token is cached in-process only and never logged;
- paths are allowlisted (no `..`/`%`), bodies capped at 64 KB, answers
  capped at 20 KB;
- refusals are audited as `custom.payments.refused`.

## Not covered

**WeChat Pay** — its v3 protocol requires merchant-certificates rotation
and platform-certificate verification. Use `mcp-bridge` with a dedicated
WeChat Pay MCP server for that provider.
