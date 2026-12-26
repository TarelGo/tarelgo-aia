# crm-connect — ten CRMs behind one hardened REST bridge

**Version:** 1.1.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). One plugin
instead of ten near-identical ones: every CRM is an adapter row with its
own auth plumbing, so Action Trees address them uniformly.

## Providers

| Provider | Auth | Secret (Plugins page) | Fixed API host |
|---|---|---|---|
| Salesforce | OAuth access token (Bearer) | `salesforce_creds` = `{"access_token": "...", "instance_url": "https://your-org.my.salesforce.com"}` | your instance |
| HubSpot | private-app token (Bearer) | `hubspot_token` = plain `pat-na1-...` | `api.hubapi.com` |
| Dynamics 365 | OAuth access token (Bearer) | `dynamics_creds` = `{"access_token": "...", "instance_url": "https://your-org.crm.dynamics.com"}` | your instance |
| Zoho CRM | `Zoho-oauthtoken` header | `zoho_token` = plain access token | config `zoho_api_domain` (default `https://www.zohoapis.com`) |
| Odoo | JSON-RPC (`db`/`login`/`api_key`) | `odoo_creds` = `{"url": "https://erp.example.com", "db": "...", "login": "...", "api_key": "..."}` | your instance |
| Pipedrive | API token in query | `pipedrive_token` = plain token | `api.pipedrive.com` |
| SugarCRM | OAuth access token (Bearer) | `sugar_creds` = `{"access_token": "...", "instance_url": "https://..."}` | your instance |
| NetSuite | OAuth 1.0a TBA (HMAC-SHA256) | `netsuite_creds` = `{"account", "consumer_key", "consumer_secret", "token_id", "token_secret"}` | `https://<account>.suitetalk.api.netsuite.com` |
| Freshsales | `Token token=<key>` header | `freshsales_creds` = `{"portal": "tenant.myfreshworks.com", "api_key": "..."}` | your portal |
| Битрикс24 | `bitrix24_creds` — JSON `{webhook_url}` | the vendor inbound webhook (auth in the URL), POST-only, `crm.<object>.add` / `crm.<object>.list` |
| AmoCRM | `amocrm_creds` — JSON `{subdomain, access_token}` | Bearer on `https://<subdomain>.amocrm.ru/api/v4`; create payloads sent as JSON arrays (the v4 contract) |
| Insightly | HTTP basic (`key:`) | `insightly_token` = plain API key | config `insightly_pod` (default `api.na1.insightly.com`) |

Access tokens expire on most platforms — this plugin consumes ready
access tokens (from your OAuth client / token manager); it never performs
the interactive OAuth dance itself.

## Actions

| Action | Params | What it does |
|---|---|---|
| `crm_providers` | — | the catalog with the exact secret format per CRM |
| `crm_test` | `provider` | cheap authenticated ping (no business data) |
| `crm_call` | `provider`, `method`, `path`, `params?`, `data?` | one call to ANY documented endpoint of the provider |
| `crm_create_record` | `provider`, `object?`, `data` | pre-mapped create endpoint; record id → `vars["crm"]["record_id"]` |
| `crm_search` | `provider`, `query`, `object?`, `limit?` | pre-mapped search endpoint; results → `vars["crm"]["json"]` |

Structured answer of every call: `vars["crm"]` =
`{provider, what, ok, status, json, text}`. `crm_create_record` also
stores `record_id` when the answer carries one.

`object` defaults per provider: Salesforce `Contact` (SObject name),
HubSpot `contacts`, Dynamics `contacts` (entity SET name), Zoho
`Contacts`, Odoo `crm.lead`, Pipedrive `deals` (endpoint segment), Sugar
`Accounts` (module), NetSuite `customer` (record type), Freshsales
`contacts`, Insightly `Contacts`.

`crm_search` per provider: Salesforce = SOQL in `query`; Dynamics =
`$filter` param or `contains(name,'<query>')`; Odoo = `search_read` with
domain `[["name","ilike",<query>]]`; the rest use the vendor search
endpoint (`/item/search` Pipedrive, `/filter` Sugar, `q=` NetSuite /
Zoho / Freshsales global search, `/Search` Insightly, HubSpot search
POST).

## Security posture

- https only — vendor hosts AND the admin-provisioned instance URLs are
  validated (`urlparse`, no userinfo, hostname allowlist regex); the
  Insightly pod and every object/module/record-type name are regex-checked,
  paths allow `[A-Za-z0-9_./:$-]` and reject `..`, `%` and backslashes;
- secrets stay in the Fernet store, never in details, logs or events —
  refusals carry reasons, not values;
- outbound bodies capped at 64 KB, answers capped at 20 KB (the kernel's
  own `ctx.http()` cap), one `httpx` client per call, 25 s timeout, no
  redirects followed;
- every refusal (unknown provider, missing/broken secret, non-https
  target, bad path/method) emits `custom.crm.refused` — the
  `security-audit` journal collects them;
- OData injection handled: the Dynamics filter escape `'` → `''`.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `api.hubapi.com`, `api.pipedrive.com`, `www.zohoapis.com`, `api.na1.insightly.com` | the FIXED vendor hosts (instance-host providers call only the URL you provision in the secret) |
| `secrets` | 10 keys (one per CRM) | credentials per provider |
| `fs` | false | no local files |
| `approvals` / `tasks` / `pride` / `ingest` | false | outbound bridge only |

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/crm-connect/tests -q
```

## Notes

- Freshsales `crm_create_record` posts your `data` verbatim to
  `/crm/sales/api/<entity>`; check your Freshsales edition for the
  wrapper key (`{"contact": {...}}`) and pass it accordingly — or use
  `crm_call` with the exact endpoint.
- NetSuite OAuth 1.0a signs URL + query params (RFC 5849, HMAC-SHA256 —
  the NetSuite-supported strong variant); realm = account id.
- Vendor API versions pinned in code: Salesforce `v60.0`, Dynamics
  `v9.2`, Sugar `v11`, NetSuite `record/v1`, Insightly `v3.1`. When a
  vendor changes an endpoint, use `crm_call` — nothing else moves.
