# analytics-connect — GA4, Power BI, Tableau behind one bridge

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Part of the **cross-system integrations wave** (user-ordered). The
analytics & reporting category: the three dominant reporting platforms
behind one uniform bridge.

## Providers

| Provider | Auth | Secret (Plugins page) | Fixed API host |
|---|---|---|---|
| Google Analytics 4 | OAuth access token, scope `…/auth/analytics.readonly` | `ga4_token` = plain token | `analyticsdata.googleapis.com` |
| Microsoft Power BI | Entra access token with `Dataset.Read.All` | `powerbi_token` = plain token | `api.powerbi.com` |
| Tableau | Personal Access Token (name + secret) | `tableau_server` = JSON `{"server", "pat_name", "pat_secret"}` | your server (https-validated) |

Access tokens expire — the plugin consumes ready tokens from your OAuth
client / token manager; it never performs the interactive OAuth dance.
The Tableau PAT sign-in happens per call (`POST /api/{version}/auth/signin`)
and the session token is used for that call only, never stored.

## Actions

| Action | Params | What it does |
|---|---|---|
| `an_providers` | — | catalog + secret formats |
| `an_test` | `provider`, `property_id?` (ga4) | cheap authenticated ping: GA4 property metadata, Power BI dataset list, Tableau PAT sign-in |
| `an_report` | `provider` + see below | GA4 `properties/{id}:runReport` (date range ≤ 730 days, ≤ 12 dimensions/metrics, limit ≤ 100), Power BI `datasets/{id}/executeQueries` (DAX), Tableau workbooks inventory |
| `an_call` | `provider`, `method`, `path`, `params?`, `data?` | generic bridge to any documented endpoint (tableau: site-scoped after sign-in) |

Structured answer of every call: `vars["analytics"]` =
`{provider, what, ok, status, json, text}`.

`an_report` params per provider:
- **ga4**: `property_id?` (or the `default_ga4_property` config),
  `start_date?` / `end_date?` (YYYY-MM-DD, defaults last 7 days),
  `dimensions?`, `metrics?` (comma string or list, default
  `activeUsers`), `limit?` (1..100).
- **powerbi**: `dataset_id` (GUID), `dax` (the DAX query string, e.g.
  `EVALUATE ROW("r", 1)`).
- **tableau**: nothing extra — lists the site's workbooks (first five
  names in the detail).

Config keys (Plugins page): `default_ga4_property` (numeric),
`tableau_api_version` (default `3.19`), `tableau_site` (contentUrl,
empty = default site).

## Security posture

- https only (fixed vendor hosts; the Tableau server URL is
  admin-provisioned, https-validated, no embedded credentials, hostname
  regex), no redirects followed, 25 s timeout;
- secrets only into the Authorization / X-Tableau-Auth headers — never
  in details, logs or events;
- path allowlist regex (no `..`, `%`, backslash), property id numeric
  regex, dataset GUID regex, DAX capped at 8 KB, answers capped at
  20 KB;
- refusals (unknown provider, missing secret, malformed date, bad GUID,
  failed PAT sign-in) emit `custom.analytics.refused`.

## Permissions

| Permission | Value | Why |
|---|---|---|
| `network` | `analyticsdata.googleapis.com`, `api.powerbi.com` | the fixed vendor hosts (Tableau rides the validated secret URL, same precedent as the CRM instance URLs) |
| `secrets` | `ga4_token`, `powerbi_token`, `tableau_server` | credentials per provider |
| `fs` | false | no local files |
| `approvals` / `tasks` / `pride` / `ingest` | false | outbound bridge only |

## Test drive (offline, no kernel)

```bash
python3 -m pytest plugins/analytics-connect/tests -q
```

## Notes

- GA4 `runReport` needs a property-scoped token: the same Google OAuth
  client used for calendar works if the `analytics.readonly` scope was
  granted.
- Power BI `executeQueries` runs **DAX** (`EVALUATE …`), not M — keep
  queries read-only; the token must have `Dataset.Read.All`.
- Tableau PATs are created per user in Account Settings; the `server`
  value is your Tableau Cloud URL (https://xxx.tableau.com) or your
  on-prem Server URL; `tableau_site` is the contentUrl of the site
  (empty for the default site).
