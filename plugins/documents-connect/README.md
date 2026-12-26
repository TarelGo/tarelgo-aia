# documents-connect

**Version:** 1.0.0 · **License:** MIT · **Author:** TarelGo

Two e-signature platforms behind one hardened AIA bridge — the documents
edition of the user-ordered integrations wave.

## Providers

| Platform | Secret | Auth |
|---|---|---|
| DocuSign eSignature | `docusign_creds` — JSON `{access_token, account_id, api_host}` | Bearer; `api_host` must be https under `docusign.net` (demo: `https://demo.docusign.net`, prod: `https://na2.docusign.net`, ...) |
| PandaDoc | `pandadoc_token` — plain API token | Bearer on `https://api.pandadoc.com` |

## Actions

- `dcm_providers` — the catalog + the exact secret format → `documents.providers`
- `dcm_test` — cheap authenticated ping (DocuSign account info, PandaDoc documents page)
- `dcm_call` — generic bridge: `{provider, method, path, params, data}` → `documents.result`; DocuSign paths may carry the `{account_id}` placeholder (substituted from the secret)
- `dcm_create_document` — DocuSign envelope (`status` defaults to `sent`), PandaDoc document → `documents.document_id`
- `dcm_document_status` — DocuSign envelope status, PandaDoc `details` → `documents.status`

## Tree example

```json
{"act": "dcm_create_document",
 "params": {"provider": "docusign",
            "data": {"status": "sent",
                     "recipients": {"signers": [{"email": "ceo@acme.com",
                                                 "name": "CEO",
                                                 "recipientId": "1"}]},
                     "documents": [{"documentId": "1", "name": "Contract",
                                    "documentBase64": "..."}}]}}
```

## Security

- https only; the DocuSign `api_host` is pinned to the `docusign.net`
  zone (no SSRF through the admin-provisioned host);
- envelope ids validated against a strict charset; `{account_id}` never
  survives unsubstituted into a URL;
- secrets live in the Fernet store, decrypted only at call time, never
  echoed in details, logs or events;
- paths allowlisted (no `..`/`%`), bodies capped at 64 KB, answers at
  20 KB; refusals audited as `custom.documents.refused`.
