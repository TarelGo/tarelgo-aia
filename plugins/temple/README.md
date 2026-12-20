# Temple 3.1.0 — память, Храм и реинкарнация

**Temple — плагин памяти и реинкарнации TarelGo AIA.** В 3.0 Discourse
скрещен с Храмом по максимуму — строго через API: форум — долговременная
каноническая память («Храм»), локальный SQLite+FTS5 — мгновенный кэш и
индекс, а очередь write-behind делает запись быстрой и неубиваемой.
Каждая сущность получает один глобальный NULL1-сигил. Ядро не тронуто.

> Носители по-прежнему на выбор: **sqlite** (по умолчанию, ноль внешних
> зависимостей), **discourse** (v3 построена вокруг него) и **remote**
> (ваш эндпоинт по `TEMPLE_REMOTE_API.md`, fail-closed).

---

## Что нового в 3.1 (THE SIGIL ECOSYSTEM — экосистема сигила)

### 0. Конвенция именования NULL1 — зафиксирована для всего пака

**Внутри — `sigil`, снаружи — NULL1.** Поле в коде, API, БД, действиях
(`temple_sigil_*`, таблица `sigils`, `payload.meta.sigil`) — `sigil`;
значение — всегда `NULL1-…`. Всё, что видит человек — панель, ошибки,
отчёты, документация — говорит **NULL1**: «Неверный NULL1: проверьте
формат NULL1-XXXXX-…», «unknown NULL1: …» — никогда «invalid sigil».
Имена машинных ошибок в аудите — тоже с null1: `null1_mismatch`,
`invalid_null1_*`. Прежнее имя поля v3.0 (`agent_sigil`) читается и
маппится в `sigil` на лету — старые данные не теряются.

### 1. Анти-спуфинг: декларация NULL1 писца

`temple_store` / `temple_put` принимают декларацию `sigil` — и ОТКАЗЫВАЮТ
чужой NULL1: никто не пишет память под чужой идентичностью. Отказ —
громкий: аудит с именем ошибки `null1_mismatch` + событие шины
**`custom.temple.denied`** (его забирает security-audit 1.2). Ключевое:
каждое событие шины `custom.temple.*` теперь несёт поле `sigil` (значение
NULL1 писца) — на нём строится вся экосистема ниже.

### 2. Экосистема: dlp-redaction 1.1, security-audit 1.2, новые плагины

- **dlp-redaction 1.1** — per-sigil DLP-политики: конфиг `sigil_policies`
  (`{"NULL1-…": {"mode": "strict", "block_threshold": "3"}}`) — пол
  режима/порог для конкретного NULL1 по его декларации; битая декларация
  громко падает в глобальную политику («invalid NULL1»), Temple её всё
  равно отклонит.
- **security-audit 1.2** — колонка `sigil` в каждой строке security-журнала
  (NULL1 поднимается наверх — поиск/фильтр/хэш-цепочка без разворачивания
  data) + подписка на `custom.temple.denied`.
- **sigil-directory** (новый плагин) — белые страницы: каталог сущностей
  (sigil ↔ agent_id ↔ класс, счётчики store/denial, first/last seen)
  ПАССИВНО из событий шины — ноль поллинга, ноль лишних вызовов.
- **sigil-reputation** (новый плагин) — реестр доверия: good (store/export)
  против bad (quarantine/leak/denied) → вердикты clean/watch/flagged/trusted
  + полураспад для патруля. Наблюдает и никогда не решает.

---

## Что нового в 3.0 (THE DISCOURSE SYNTHESIS)

### 1. NULL1-сигилы — слой идентичности

`NULL1-XXXXX-XXXXX-XXXXX-XXXXX-XXXXX-C` — 25 символов Crockford Base32
+ контрольный символ (mod-37, веса 2ⁱ). Выдаётся **один раз** на сущность,
идемпотентно; класс определяется породой агента из ядра: **AIA → PRM,
AIKI → HNT, NEURO → ADV**, остальное — `sigil_class_default` (EXT).
Сущности не плодятся: сигил — «псевдоним» поверх реального `agent_id`.

| Действие | Что делает |
|---|---|
| `temple_sigil_issue` | выдать сигил (agent_id + класс; повторный вызов вернёт тот же) |
| `temple_sigil_resolve` | agent_id → NULL1 |
| `temple_sigil_lookup` | NULL1 → agent_id, класс, узел (TGA) |
| `temple_sigil_validate` | формат + контрольный символ (offline) |

Сигил путешествует везде: `payload.meta.sigil` в каждом фрагменте (в v3.0
поле называлось `agent_sigil` — при чтении маппится), поле `sigil` в
каждом recall-хите, `sigil` в каждой записи аудита и в каждом событии
шины, и в **заголовке темы агента** в Discourse:
`Храм памяти: <agent> · NULL1-…` (легаси-фраза «Храм памяти: <agent>»
остаётся подстрокой — старые phrase-поиски продолжают находить v3-темы).

### 2. Два уровня хранения — и Discourse побеждает

| Уровень | Что | Роль | Источник истины |
|---|---|---|---|
| Discourse | категория Храма, тема на агента (реальные теги Discourse), посты-фрагменты | долговременный «Храм», переживает переезды | да |
| SQLite | `temple_index.db` (горячий FTS5-индекс) + `temple.db` (канонические конверты при driver=sqlite) | кэш + мгновенный recall | нет — производный |

- Тема агента создаётся с **реальными тегами Discourse** (`temple`,
  `agent-…`, `class-…`, `null1-…`); если тегинг на форуме выключен — тихий
  повтор без тегов.
- `auto_provision_category=true` — Temple **создаст категорию Храма сам**
  через `POST /categories.json` (когда category_id пуст).
- `temple_ping` проверяет здоровье Храма по API: существование Хранителя
  (`GET /u/:username.json`) и категории (`GET /c/:id/show.json`).
- Приватность: private — PM Хранителю; shared — только явный opt-in
  с DLP + HITL. При расхождении побеждает Discourse, кэш переписывается.

### 3. Очередь синхронизации (write-behind) — скорость и живучесть

- `temple_put/store` пишет в локальный индекс **мгновенно** и сразу везёт
  конверт в Discourse; transient-сбой (транспорт, 429, 5xx — после
  встроенных ретраев с backoff) кладёт конверт в **sync_queue**, и действие
  отвечает ok («queued») — запись не потеряна.
- Доставка: `temple_sync {direction: push}` или просто **temple_patrol**
  (ретрай в Patrol); бюджет за проход — `sync_flush_budget` (10),
  экспоненциальный backoff 30 с × 2^attempts (cap 1 ч), устойчивый 4xx —
  честный **dead-letter** (виден в `temple_sync_status`).
- `temple_sync_status` — pending/dead, ближайший ретрай, последняя
  доставка, сэмпл ошибок.
- `async_write=false` возвращает поведение v2 (сбой форума = громкий отказ).
- Чтение: recall отвечает из FTS5 мгновенно; у агента с пустым кэшем —
  TTL-страж (`cache_ttl_sec`, 300 с) пропускает ресинк темы из Храма,
  результат кэшируется обратно.

### 4. Анти-утечки

- **DLP+PII перед записью**: секреты (ключи, токены, `Bearer …`) и PII
  (email, телефоны, Telegram-ники, приватные IP, номера карт с проверкой
  Luhn) вырезаются до отправки в ЛЮБОЙ носитель. `redact_pii` — тумблер
  PII; секретная редакция не отключается.
- **Leak-guard — финальная сеть перед egress**: собственные креды плагина
  (`discourse_api_key`, `remote_token`) и приватные ключи не попадут в
  Храм ни в каком виде — срабатывание громко отказывает записи и падает в
  аудит + событие `custom.temple.leak`.
- Секреты живут только в Fernet-сторе ядра (расшифровка на вызове) — в
  память идут ссылки, никогда значения.
- Checksum SHA-256 каждого фрагмента: несовпадение при чтении/ресинке →
  **карантин**, не память. Инъекция-скрининг shared-фрагментов + рамка
  UNTRUSTED_DATA при выдаче чужого.
- HITL: export, запись в shared, replace-импорт, Pyre, Reincarnate, UNBIND
  — молчание = REJECT.
- **Аудит**: каждое store/forget/export/import/quarantine/sync/leak —
  JSONL-журнал + событие шины; `security-audit` (с 3.0) подписан на все
  `custom.temple.*` и пишет их в свой security-журнал (кто, сигил,
  topic_id/post_id, результат).

### 5. Ритуалы — всё на месте (v2 → без изменений по контракту)

Vow (неизменяемые фрагменты), Pyre (безопасное стирание), Chronicle
(история версий), Confession, Invocation, Offering, Lineage, Repentance,
Vigil, Wanderer (TTL), Patrol (домашнее хозяйство), Snapshot (ледник
PRIMARY-памяти с checksum-манифестом и TGID), **Reincarnate** — сброс
агента до первичной памяти; `all_aiki:true` — весь прайд AIKI под вожаком
AIA одним одобренным вызовом. На чистом инстансе снимок сначала тянется
из Храма (Discourse) — реинкарнация переживает переезд ВПС.

---

## Минимальный footprint на ВПС

Один SQLite-файл, стриминговые JSONL-журналы, bounded LIMIT-ы, бюджетная
очередь с кулдауном. **Никаких потоков, демонов и фоновых процессов** —
бюджет RAM ядра AIA (150–200 МБ) не трогается. Паузы между постами и
TTL-кэши берегут rate-limit Discourse и CPU.

## Совместимость с TarelGo Gate / Gate AI

Проверено и зафиксировано: **ортогонально**. TarelGo Gate — token-gated
доступ (JWT, уровни по балансу $TARELGO); Gate AI (роадмап Gate) —
OAuth 2.0 SSO для Discourse, слой **браузерных** сессий. Temple работает
серверными API-ключами (`Api-Key`/`User-Api-Key`) — SSO-слой Gate не
пересекается с ним: оба могут стоять на одном форуме. Точка будущей
интеграции: JWT-claim Gate AI может нести NULL1-сигил — контракт Temple
менять не придётся.

---

## Конфиг (plugin.yaml, ключевые)

`driver` (sqlite | discourse | remote) · `sigils` · `sigil_class_default` ·
`async_write` · `sync_flush_budget` · `sync_cooldown_sec` · `cache_ttl_sec` ·
`redaction` · `redact_pii` · `leak_guard` · `auto_provision_category` ·
`temple_category_name` · `base_url` · `auth_mode` · `category_id` ·
`keeper_username` · `mode` · лимиты (`max_fragment_kb`,
`max_fragments_per_agent`, `batch_size`, `max_import_items`).

Смена ИСПОЛЬЗУЕМОГО носителя на лету запрещена — единственная дверь:
`temple_migrate {to: …, purge?: true}` (ids/версии/checksums сохраняются).

## Быстрый старт (tree)

```json
{
  "op": "THEN",
  "items": [
    {"act": "temple_sigil_issue", "params": {"agent_id": "2"}},
    {"act": "temple_put", "params": {"kind": "fact", "key": "language",
                                     "value": "ru"}},
    {"act": "temple_recall", "params": {"q": "{text}", "agent_id": "2"}},
    {"act": "temple_sync", "params": {"direction": "both"}},
    {"act": "temple_patrol", "params": {}}
  ]
}
```

Примеры: `examples/temple-sync-and-sigils.json` (v3-синхронизация и
сигилы), `examples/temple-reincarnation.json`, `examples/temple-night-sleep.json`.

## События шины

`custom.temple.store` · `.forget` · `.export` · `.import` · `.quarantine`
· `.consolidate` · **`.sync`** · **`.leak`** · **`.sigil`** ·
**`.denied`** (3.1 — отказ записи: чужая декларация NULL1, чужая память)
— все с 3.0 забирает security-audit в security-журнал; `sigil` (NULL1
писца) едет в payload каждого события.

## Тесты

```bash
PYTHONPATH=<клон tarelgo-aia> python3 -m pytest plugins/temple/tests/ -q
# 71 passed: легаси v1-поведение, драйверная волна v2, синтез v3,
# конвенция NULL1 и анти-спуфинг v3.1
```

Интеграционный прогон с РЕАЛЬНЫМ Discourse (полный цикл: put → пост в
категории Храма → recall из Discourse → forget → snapshot → reincarnate
на чистом инстансе; write-behind: недоступен → pending → доставлено;
checksum; NULL1 в тегах; журнал security-audit без секретов) — одна
команда:

```bash
docker compose -f docker-compose.test.yml up --abort-on-container-exit test
```

Compose-стек и сценарий: `docker-compose.test.yml` в корне репозитория +
`tests/test_temple_integration_discourse.py` (без env аккуратно SKIP,
CI-джоб `integration-discourse` — continue-on-error).
