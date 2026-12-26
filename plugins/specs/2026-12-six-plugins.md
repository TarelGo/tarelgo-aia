Reviewed the repository: the kernel is on Plugin API 2.1, 51 built-in plugins (security, channels, publishing, listeners, forums, composition, observability). The API gives plugins declarative permissions (network, secrets, approvals, ingest) and isolates them through a capability-scoped context. Below — five plugins for your tasks, with international, Russian and Chinese compatibility right away.

---

1. 🌐   Web Eye — the eyes and hands of the pride (Browser/RPA + Vision/OCR)

Why: most consumer actions (booking, cart, form, receipt check, price comparison) have no open API — they are done through a browser. The plugin gives the agents a universal way to "see" a page (screenshot → OCR/Vision) and "press" (form filling, clicks). Without it 70% of the "Act!" scenarios do not work.

Providers:

· Global (default): Playwright/Puppeteer + Tesseract/PaddleOCR; optionally Google Vision, AWS Textract, Azure AI Vision.
· Russia: Yandex Vision OCR, Yandex SmartCaptcha — separate adapters.
· China: Baidu OCR, Tencent Cloud OCR — separate adapters.

Key actions: browser.open, browser.click, browser.fill, browser.extract, vision.ocr, vision.describe.

How it fits: runs in the sandbox-runner, requires permissions.network (a domain whitelist), before a form submit/payment — wait_approval. The provider is chosen in plugin.yaml.

---

2. 📞   Pride Call — voice and telephony

Why: the items "Call me…" and "Call so I can get out of the meeting" require an outbound call with a voice message. The plugin connects TTS (speech synthesis) with telephony and lets the agent initiate a call on request.

Providers:

· Global: Twilio, Vonage, Plivo, Telnyx, universal SIP; TTS — ElevenLabs, OpenAI TTS, Azure Speech, locally Piper.
· Russia: Voximplant, MTS Exolve, Zadarma, Yandex SpeechKit.
· China: Alibaba Cloud Voice, Tencent Cloud Call — separate adapters.

Key actions: call.outbound, tts.synthesize, call.play_message, call.hangup.

How it fits: permissions.network + secrets (provider tokens), HITL before the call, call/day limits via the resource-limiter, audit in the security-audit.

---

3. 📧   Courier — mail and digests

Why: "Find the urgent letters for the week", "Send me the main things from my mail once a week", "Collect the main things from today's letters". The plugin reads the inbox, classifies (urgent/important/spam) through NEURO and on a schedule delivers a digest to Telegram/mail.

Providers:

· Global: IMAP/SMTP (universal), Gmail API, Microsoft Graph (Outlook), Fastmail JMAP.
· Russia: Yandex.Mail API, Mail.ru API.
· China: QQ Mail API, NetEase Mail — separate adapters.

Key actions: mail.list, mail.read, mail.classify, mail.digest, mail.search.

How it fits: secrets for OAuth/app passwords, the letter body is not logged, HITL before an auto-reply, the schedule through Patrol.

---

4. 📄   Scribe — documents and PDF

Why: "Prepare a self-ban application", "Prepare a tutor request", "Fix the errors in a document", "Assemble the match schedule into a PDF". The plugin generates PDF from HTML templates, fills standard forms, edits DOCX and returns diff corrections.

Providers:

· Global: WeasyPrint (HTML→PDF), ReportLab, python-docx, Google Docs API, Microsoft Graph Word.
· Russia: an RF template pack (self-ban, government services) — a separate template module, not in the kernel.
· China: templates for the local government forms — a separate package.

Key actions: doc.generate_pdf, doc.edit_diff, doc.fill_template, doc.export.

How it fits: permissions.fs (whitelisted directories only), HITL before sending/signing, the result can be saved to Connects (disk) or sent through Courier.

---

5. 🗺️   Atlas — maps and local search

Why: "Show the New Year fairs/rinks on the map", "Find a bouquet with delivery within an hour", "Compare prices with delivery included". The plugin searches places by category and geolocation, builds routes, returns links and geo data.

Providers:

· Global: Google Places/Geocoding, Mapbox, OpenStreetMap (Nominatim + Overpass), Foursquare Places; routes — Google Directions, Mapbox Directions, OSRM.
· Russia: Yandex Maps API, 2GIS API.
· China: Amap (Gaode), Baidu Maps — separate adapters.

Key actions: places.search, places.nearby, maps.route, maps.link.

How it fits: permissions.network (a domain whitelist), result caching, request limits, HITL before a booking/order (a bundle with Web Eye).

---

🎯   Summary

Plugin Global default RF adapter China adapter
Web Eye Playwright + Tesseract Yandex Vision Baidu OCR
Pride Call Twilio/SIP + Piper/OpenAI TTS Voximplant/Exolve Alibaba/Tencent Voice
Courier IMAP + Gmail/Graph Yandex/Mail.ru QQ/NetEase Mail
Scribe WeasyPrint + python-docx RF templates China templates
Atlas OSM/Google/Mapbox Yandex Maps/2GIS Amap/Baidu Maps

The general principle for the developer: every plugin declares providers in plugin.yaml; the active provider is chosen by config. The international ones — by default, the Russian and Chinese ones — separate adapters plugged in without changing the kernel. All the plugins use permissions.network/secrets/fs, wait_approval and sandbox where needed — this matches Plugin API 2.1.


one more plugin:

📋   Spec: the diagnostics-dashboard plugin

1. Goal

A lightweight aggregator plugin that collects diagnostics from net-doctor and tarelgo-logs into a single dashboard. Does not duplicate their logic but calls their ready-made actions and merges the result.

2. Dependencies

· net-doctor — the actions net_report, llm_ping, net_dns_check, net_probe.
· tarelgo-logs — the actions log_health, log_stats, log_search, log_export.
· Both are disabled by default; the plugin must work with partial availability too.

3. Plugin actions

Action What it does
dashboard.overview Full overview: network + logs + provider status
dashboard.providers LLM provider status (llm_ping for each)
dashboard.errors Latest errors from tarelgo-logs (a time/provider filter)
dashboard.health Brief status: ok / degraded / down

4. dashboard.overview logic

1. Check dependency availability (on_load → the degraded flag).
2. Call net_report (a 10 s timeout).
3. Call log_health + log_stats (a 10 s timeout).
4. Merge into JSON:
   ```json
   {
     "network": {...},
     "logs": {...},
     "providers": [{"name": "openrouter", "status": "401", "latency_ms": 120}],
     "partial": false,
     "generated_at": "..."
   }
   ```
5. If a dependency is unavailable — return partial data + warnings: ["net-doctor disabled"].

5. Config (plugin.yaml)

```yaml
diagnostics_dashboard:
  enabled: true
  cache_ttl_sec: 30
  timeout_sec: 10
  show_partial: true
  auto_enable_dependencies: false   # optional
```

6. UI

· If Plugin API 2.1 supports provides_ui_config — a simple panel: a "Network / Logs / Providers" table + a "Refresh" button.
· Otherwise — output through the notify-hub (Telegram/Discord) or an action in the Trail.

7. Security

· permissions.tasks: true — calling other plugins' actions.
· permissions.network: true — only if the aggregator makes light checks itself.
· Stores no secrets.
· Results and errors — into the security-audit.
· Fail-closed: if a dependency does not answer — do not crash, return degraded.

8. Optional: pulling in the dependencies automatically

· If the pride_control right is available (API 2.2) — try to enable net-doctor and tarelgo-logs at start.
· Otherwise — only a warning in the UI: "Enable net-doctor and tarelgo-logs for the full picture".
· Auto-enable is off by default (auto_enable_dependencies: false).

9. Deliverables

☐ plugin.yaml + main.py with the four actions.
☐ The dependency check in on_load + the degraded status.
☐ Caching (cache_ttl_sec).
☐ Tests: both dependencies enabled; one disabled; both disabled; timeout.
☐ README: a dashboard.overview example and a panel screenshot (if UI).
☐ A security-audit record on every call.

10. Work order

1. The plugin skeleton + the on_load dependency check.
2. dashboard.overview + dashboard.health.
3. dashboard.providers + dashboard.errors.
4. UI/notifications.
5. Tests and README.
