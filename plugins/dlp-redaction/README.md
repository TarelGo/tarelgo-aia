# dlp-redaction

**Version:** 1.1.1 · **License:** MIT · **Author:** TarelGo

The free, **default-on** data-loss-prevention plugin of TarelGo AIA
(Plugin API 2.0, Wave S2). It screens credentials and personal data
flowing THROUGH the agent — in any direction.

## The four screening surfaces

| Hook | Surface | What can happen |
|---|---|---|
| `before_llm_call` | prompt + untrusted chunks | redact in untrusted data (protect) / also in the prompt (strict) / block dumps |
| `after_llm_call` | model draft | redact before it flows into publish actions |
| `before_tool_call` | rendered params | redact secret values in the outgoing action |
| `after_tool_call` | result detail | redact a read `.env` before it flows further |

The system prompt is never modified. `wait_approval` is skipped.

## Detector families

**secrets** (always on, high precision): `private_key`, `aws_key`
(AKIA…), `api_key_sk` (sk-…), `github_token` (ghp_/github_pat_…),
`slack_token` (xox…), `google_api_key` (AIza…), `telegram_bot_token`,
`jwt`, `auth_header` (Authorization: Bearer …), `password_field`.

**pii** (opt-in, `families: secrets,pii`): `email`, `credit_card`
(Luhn-verified — random digit groups and version numbers stay clean).

## Modes

| `mode` | Behavior |
|---|---|
| `observe` (default) | find + mark `meta.security.dlp` + emit `custom.dlp.finding`; change NOTHING — full compatibility out of the box |
| `protect` | redact SECRETS in untrusted input, LLM output, params, results; PII only flagged |
| `strict` | redact secrets+PII on every surface (prompt too) and BLOCK any payload with >= `block_threshold` findings |

`block_threshold` (default 5) exists because a redactable dump is still a
dump: one leaked key is masked, twenty are an exfiltration attempt.

## Event

`custom.dlp.finding` — `{scope, action, families, count, run_id,
agent_id, source}`; consumed by `security-audit`. Values never leave the
plugin — only family names and counts.

## Honest limits

- Regex + Luhn, not entropy analysis: a custom high-entropy token without
  a recognizable prefix is out of reach; we price false positives higher
  than false negatives.
- Scan cap is 12 KB per surface — payloads beyond that are only partially
  screened (bounded work per hook on a 2 GB VPS).
- Masked text is not recoverable by the agent — by design. The admin owns
  the original data.

## Example

`dlp-redaction` has no tree actions: it registers kernel decision-point hooks
(before_llm_call, after_llm_call, before_tool_call, after_tool_call), and the kernel invokes it
automatically on every matching call — no Trail node needed. Watch its
verdicts on the Plugins page and in the `security-audit` journal:

```json
{"event": "custom.guard.verdict", "plugin": "dlp-redaction"}
```

Enable the plugin on the Plugins page; every config key has a hover
tooltip there. See `plugin.yaml` for the full manifest.
