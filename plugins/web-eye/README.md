# web-eye — the eyes and hands of the pride (Browser/RPA + Vision/OCR) for TarelGo AIA

**Version:** 1.0.3 · **License:** MIT · **Author:** TarelGo

Official TarelGo Development plugin for [TarelGo AIA](https://github.com/TarelGo/tarelgo-aia).
Most consumer actions — booking, a cart, a form, a receipt check,
price comparison — have no public API: they live behind a browser. The adapters give
AIKI a *voice*, github-bridge gives it *hands* on GitHub; **web-eye gives eyes and hands on
the rest of the web**: the agent "sees" a page (screenshot → OCR/Vision) and
"clicks" it (open / click / fill / extract) — through a local Playwright bridge and
provider vision adapters. Thin kernel, thick plugins — the kernel stays untouched.

| Action | What it does |
| --- | --- |
| `we_open` | open a page in the bridge browser (allowlist check) → `page_id`, title, final URL |
| `we_click` | click a selector/text; `submit=true` — HITL (execute-on-approve) |
| `we_fill` | fill form fields (values are **never** logged); `submit=true` — HITL |
| `we_extract` | read text / links / table / html off the page, clipped to the limit |
| `we_ocr` | OCR an image (page screenshot, `image_url` or `image_b64`) with the active provider |
| `we_describe` | describe an image — labels + OCR text (full labels with google-vision) |

## Providers (switch with one config key, the kernel stays untouched)

| Provider | `we_provider` | Secrets | What it does |
| --- | --- | --- | --- |
| Tesseract on the bridge (default, no keys) | `bridge-tesseract` | — | OCR |
| Google Vision | `google-vision` | `webeye_google_vision_key` | OCR + labels (`we_describe`) |
| Yandex Vision (Russia) | `yandex-vision` | `webeye_yandex_vision_key` | OCR (ru/en) |
| Baidu OCR (China) | `baidu-ocr` | `webeye_baidu_ocr_api_key`, `webeye_baidu_ocr_secret_key` | OCR |

## Security — fail-closed at every step

- **Domain allowlist** `we_domain_allowlist` (fnmatch globs against the host, e.g.
  `booking.*, *.aviasales.ru`). **Empty = every browser op is refused.**
  OCR/describe are not restricted by the allowlist — they read images, not pages.
- **HITL before submit**: `we_hitl_forms=true` (the default) — `we_click`/`we_fill`
  with `submit=true` defer to a kernel approval and execute only after
  "approve" (the `tarelgo-webeye-hitl` thread, execute-on-approve like
  github-bridge). Silence before the TTL — REJECT. Filling without submit
  needs no human.
- **Value privacy**: `audit.jsonl` keeps field names and their count,
  never values; the `we_fill` card does not echo values back either.
- Extracts are clipped by `we_extract_max_chars` with a `[TRUNCATED]` marker;
  `image_b64` > 100 KB — a warning in the log.
- Every call is audited in `data/plugins/web-eye/audit.jsonl`, events go on the event bus
  as `custom.tarelgo.webeye.*` (open / fill / extract / vision / deferred.*).

## Setup

1. Copy the folder into the main repo's `plugins/` (or `AIA_PLUGINS_DIR`) →
   Plugins page → **Rescan** → **Enable** web-eye.
2. Start the bridge: `pip install -r requirements-bridge.txt && playwright install
   chromium && python main.py serve` (default `127.0.0.1:8795`; URL —
   config `we_bridge_url`, optional token — secret `webeye_bridge_token`).
3. Fill in the config: `we_domain_allowlist` is **mandatory** (otherwise every
   browser op is refused), pick the provider in `we_provider` + its secrets.
4. OCR with a cloud provider works without the bridge; browser ops without it
   return a clean "bridge unreachable — start it" error.

## Trail example

See `examples/trail.web-eye.json`: open a page → read it →
`wait_approval` in MAX/WhatsApp/WeChat → fill+submit (the second barrier —
the plugin's HITL gate) → OCR the receipt as proof.

```
we_open → we_extract → wait_approval → we_fill (submit=true) → we_ocr
```

## Tests

`python -m pytest tests/ -q` — 23 tests, fully offline (fake kernel
context + mocked HTTP): allowlist fail-closed, HITL approve/reject/TTL, value
privacy, extract clipping, all four providers, bridge degradation.

## Status

- v1.0.0, Plugin API 2.x, `on_failure: fail-closed`, `default_on: false`.
- Live runs: the bridge with real Chromium against a test site + Google/Yandex/Baidu
  keys — the next step once the secrets are wired up.
- On the roadmap: sessions with cookies between calls, `we_screenshot` saved
  into Connects, integration with Atlas (HITL before booking) and Courier (receipts into the digest).
