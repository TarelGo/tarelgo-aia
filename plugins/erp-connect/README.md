# erp-connect

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Two ERP/accounting systems behind one hardened AIA bridge — the ERP
edition of the integrations wave (Russia + India: 1C and Tally).

## Providers

| ERP | Secret | Notes |
|---|---|---|
| 1C:Enterprise | `onec_creds` — JSON `{url, username, password}` | OData `/standard.odata` over HTTP basic. The publish URL must be https UNLESS the host is loopback/private (plain http allowed on the LAN — same policy as `mcp-bridge`). Cyrillic entity paths are percent-encoded automatically. |
| TallyPrime | `tally_creds` — JSON `{host, port}` | The local XML gateway (default port 9000). Tally has NO authentication and NO TLS → the plugin REFUSES public hosts outright; only loopback/private-range targets pass. |

## Actions

- `erp_providers` — the catalog + the exact secret format → `erp.providers`
- `erp_test` — 1C `$metadata` fetch / tiny Tally `DayBook` export
- `erp_call` — generic bridge: 1C OData `{method, path, params, data}` or a raw Tally envelope `{data: {xml}}` → `erp.result`
- `erp_odata_query` — 1C OData GET with `$filter / $select / $top (≤100) / $orderby / $expand / $search`; string options are quote-escaped → `erp.result`
- `erp_tally_export` — builds the canonical `Export` envelope (REPORTNAME + SVFROMDATE/SVTODATE/SVCURRENTCOMPANY, all xml-escaped; dates in `YYYYMMDD`) → `erp.result`

## Tree examples

```json
{"act": "erp_odata_query",
 "params": {"provider": "1c", "resource": "Catalog_Контрагенты",
            "query": {"$top": 5, "$orderby": "Description"}}}
```

```json
{"act": "erp_tally_export",
 "params": {"provider": "tally", "report": "DayBook",
            "from": "20260401", "to": "20260430"}}
```

## Security

- 1C: https enforced for public hosts; userinfo-free URLs; `$-options`
  escaped; POST requires a resource path;
- Tally: private hosts ONLY (the gateway cannot authenticate, so public
  exposure is refused at the URL check); report names allowlisted
  (`^[A-Za-z][A-Za-z0-9_ ]{0,60}$`); dates strict `YYYYMMDD`; all XML
  values escaped via `xml.sax.saxutils.escape`;
- secrets live in the Fernet store, decrypted only at call time, never
  echoed in details, logs or events; answers capped at 20 KB;
- refusals audited as `custom.erp.refused`.
