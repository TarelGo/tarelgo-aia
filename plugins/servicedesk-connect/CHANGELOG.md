# Changelog — servicedesk-connect

## 1.0.0 — 2026-12-27

Initial release: Zendesk, Freshdesk and Intercom behind one hardened
bridge (sd_providers / sd_test / sd_call / sd_create_ticket / sd_search).
Subdomain hosts https-validated; Freshdesk search strings escaped; the
Intercom ticket create uses the native `ticket_attributes` envelope;
refusals audited as custom.servicedesk.refused.
