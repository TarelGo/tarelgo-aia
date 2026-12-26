# Changelog — erp-connect

## 1.0.0 — 2026-12-27

Initial release: 1C:Enterprise (OData) and TallyPrime (XML gateway)
behind one hardened bridge (erp_providers / erp_test / erp_call /
erp_odata_query / erp_tally_export). 1C plain http restricted to private
hosts; Tally restricted to private hosts outright (no auth in the
gateway); OData options and Tally XML values escaped; refusals audited
as custom.erp.refused.
