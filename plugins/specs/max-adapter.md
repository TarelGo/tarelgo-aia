# 📦 ТЗ: max-adapter (P1)

**Цель:** дать AIKI-агентам отправлять сообщения и запрашивать HITL-подтверждение в мессенджере MAX через официальный Bot API (`platform-api2.max.ru`).

**Стек и зависимости:** Python, `httpx` + собственные pydantic-модели (официальные SDK у MAX — только TS и Go, свой тонкий клиент); входящие — через ingest-дверь ядра (`on_ingest`, Plugin API ≥1.4), для long polling — фоновый поток плагина; собственный FastAPI-роутер не нужен. Кнопки и ответы на callback — по схемам `InlineKeyboardAttachment` / `CallbackAnswer` из dev.max.ru.

**Авторизация:** `max_bot_token` (access_token бота, постоянный) — только в secrets-хранилище; передаётся заголовком `Authorization: <token>` (передача токена в query-параметрах больше не поддерживается). Базовый домен — `platform-api2.max.ru` (не `platform-api.max.ru`); на сервере добавить сертификат Минцифры в доверенные.

**Входящие события** (оба режима, конфиг `transport: webhook | long_polling`):

- **Webhook (продакшен).** `POST /subscriptions` с телом `{url, secret, update_types}`. URL — публичный HTTPS:443 с CA-сертификатом, указываем ingest-дверь ядра: `https://<host>/ingest/max-adapter?key=...`. `secret` (5–256 символов, `A–Z a–z 0–9 -`) приходит в каждом обновлении заголовком `X-Max-Bot-Api-Secret` — сверять constant-time, при несовпадении отклонять delivery (raise в `on_ingest`). Подписка только на нужные типы: `message_created`, `message_callback`, `bot_started`. Требование MAX: ответ 200 за 30 с (ingest-дверь с hook-таймаутом 15 с укладывается); если доставок не было 8 часов — автоподписка слетает, поэтому фоновый health-check (`GET /subscriptions`) и автоматическая переподписка. Один endpoint обслуживает один бот; webhook и long polling одновременно включать нельзя.
- **Long polling (dev/fallback, без открытых портов).** `GET /updates?marker=&timeout=30&types=...` в одном фоновом потоке; курсор `marker` хранится в kv плагина, после рестарта продолжение с последнего маркера. Официально режим только для разработки/тестирования.

**Отправка сообщений:**

- Текст: `POST /messages?chat_id=…` (или `user_id=…` для диалогов), тело: `text` ≤ 4000 символов, `format: html | markdown`, `notify`, `disable_link_preview`, `link` (reply/forward).
- Вложения (до 12): `image / video / audio / file` через двухшаговую загрузку `POST /uploads?type=…` → URL → токен в сообщение; файлы до 4 ГБ; обработка асинхронная — ловить `attachment.not.ready` и ретраить отправку.
- Кнопки: attachment `inline_keyboard`; ≤ 30 рядов, ≤ 7 кнопок в ряду (ряды с `link/open_app/request_*` — ≤ 3), текст кнопки 1–128 символов, `payload` ≤ 1024; для HITL — только `callback`-кнопки с intent-цветом (positive/negative).
- Проактивность: диалог инициирует пользователь (`bot_started` / `message_created`); 24-часового окна и шаблонов, как в WhatsApp, в MAX нет — уведомления вне диалога отправляются в групповые чаты/каналы, где бот администратор. Список чатов бота через `GET /chats` не собирать — метод закрыт с июня 2026; `chat_id` фиксируется в config плагина при подключении бота.

**Обработка ответов:** update `message_callback` несёт `callback {callback_id, payload}`; маппинг payload → verdict в ядро: `approve` / `reject` / `custom:<id>`. Ответ нажавшему — `POST /answers` (`CallbackAnswer`): одним вызовом и тост-уведомление, и обновление карточки (статус «принято»). Вердикт атрибуцируется как `by="max:<user_id>"`.

**HITL-интеграция:** действие `hitl.request` в ядре формирует запрос, адаптер фоновым потоком опрашивает `ctx.approvals_pending()`, отправляет карточку с кнопками «Одобрить / Отклонить» (+ custom-кнопки из запроса) в config-чат `hitl_chat_id`, ждёт `message_callback`, резолвит `ctx.approval_resolve(id, approved, by="max:<user_id>")` и резюмирует Тропу. Отдельные approvals (`ctx.approval_request`) анонсируются в тот же канал.

**Схема HITL-потока:**

```mermaid
sequenceDiagram
    autonumber
    participant Core as Ядро AIA (Тропа)
    participant Plugin as max-adapter
    participant MAX as MAX Bot API
    participant Human as Руководитель (MAX)

    Core->>Core: wait_approval: пауза Тропы, pending approval (TTL)
    Plugin->>Plugin: фоновый опрос ctx.approvals_pending()
    Plugin->>MAX: POST /messages — карточка + кнопки Одобрить/Отклонить
    MAX->>Human: сообщение с кнопками
    Human->>MAX: нажатие кнопки (payload: approve | reject | custom:42)
    MAX->>Plugin: update message_callback (webhook → on_ingest / long polling)
    Plugin->>MAX: POST /answers — тост + обновление статуса карточки
    Plugin->>Core: ctx.approval_resolve(id, approved, by="max:12345")
    Core->>Core: вердикт применён, Тропа резюмируется (approved → THEN, reject → fallback)
    Note over Core,Human: тишина до истечения TTL = REJECT (nightly maintenance ядра)
```

**Лимиты и безопасность:**

- Rate: 30 запросов/с на бота, 2 сообщения/с на чат; 429 — экспоненциальный backoff с джиттером, уважать `Retry-After` при наличии.
- Редактирование/удаление своих сообщений — только в течение 24 часов: статус на HITL-карточке обновлять сразу после нажатия, отложенные правки невозможны.
- Входящие — fail-closed: проверка `X-Max-Bot-Api-Secret`, allowlist `admin_user_ids` в config для права вердикта; дневной кап ingest-двери `AIA_PLUGIN_INGESTS_PER_DAY` (по умолчанию 500) поднять до ≥ 5000 — каждое сообщение чата расходует его.
- Секреты (`max_bot_token`, `max_webhook_secret`) — только в secrets-хранилище, не в логах; аудит — в security-audit.
- Наблюдаемость: логировать `mid` (message_id), `callback_id`, `status`, `latency`, `error_code`; собственные события — `custom.max.*` через event bus (Plugin API ≥2.0).

**Тестирование:** бот создаётся в платформе dev.max.ru («Чат-боты» → токен) без верификации — этого достаточно для тестов в личном диалоге; для событий из групповых чатов бот должен быть администратором. Тестовый контур — long polling без публичного HTTPS, затем webhook через ingest-дверь. Публикация и продакшен — верифицированное юрлицо/ИП РФ (до 5 ботов на организацию; самозанятые и нерезиденты не верифицируются); токен может быть отозван за нарушение правил платформы.

**Deliverables:** plugin.yaml, main.py (transport: webhook | long_polling + отправка + кнопки), тесты на `X-Max-Bot-Api-Secret`, маппинг callback → verdict, backoff 429 и `attachment.not.ready`, пример Тропы `hitl.max`.

---

# 💎 Общее для всех трёх адаптеров

- Контракт ядра: `message.send`, `hitl.request`, `chat.read` — адаптеры реализуют их, ядро не меняется. Имена action-узлов в дереве — без точек: `max_send` / `max_hitl` / `max_chat_read` (валидатор AIA допускает только `[a-z][a-z0-9_]{1,39}`).
- `chat.read` для MAX реализуется нативно через `GET /messages` (история чата с фильтрами по `chat_id` и времени) — возможность, которой нет в Bot API WhatsApp и WeChat.
- Безопасность: fail-closed, аудит в security-audit, секреты — только в secrets.
- Наблюдаемость: логировать `message_id`, `status`, `latency`, `error_code`.
- Очередь: WhatsApp — первым (P0: быстрее тестируется, шире рынок), MAX — вторым (P1: тестирование без верификации, ру-аудитория), WeChat — третьим (сложнее с верификацией, закрывает Азию).
