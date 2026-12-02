# Архитектурный и инженерный аудит QBT

Срез: ветка `develop` @ `b8ac8af`, 2026-12-02. Исходный код не менялся.

Как помечены выводы:
- **[V]** — проверено по коду или командой.
- **[S]** — гипотеза, требует проверки.
- **[A]** — допущение.

**Что запускалось:**
- `cargo test --workspace --locked` с чистой сборкой: прошло 85 тестов (engine 61, report 12, cli 12), 0 упало, сборка заняла 6 мин 15 с. [V]
- Локальный прогон сценария e2e `--strategy all --min-notional 1` во временную папку. [V]

**Что не запускалось:**
- Python-тесты платформы: нужны Postgres, Chromium и S3.
- `clippy` локально: он есть в CI.
- `cargo audit` и `pip-audit`: не установлены.
- Docker и Compose.

---

## 1. Executive summary

QBT — local-first движок для бэктестов. Ядро на Rust (engine → report → CLI). Платформа на Python: FastAPI плюс воркер, Postgres как очередь и каталог, опционально S3. Вокруг них — SDK, MCP-сервер и web-интерфейс на vanilla JS.

**Общая оценка.** Кодовая база заметно выше среднего по дисциплине корректности:
- аренда задач с fencing по `attempt` и часам БД;
- content-addressed датасеты;
- детерминированный replay с xxh3-отпечатками данных и бинарника;
- golden-сравнение ledger по SHA-256 в e2e;
- restore бэкапа проверяется в CI.

Слабые места лежат в эксплуатации, а не в ядре:
- нет retention и сборки мусора по данным;
- неполное восстановление «зависших» задач;
- нет наблюдаемости;
- воспроизводимость Python-сборок не обеспечена;
- нет release и supply-chain пайплайна.

**Подтверждённых P0 нет.** Главное, что стоит сделать в первую очередь:

| # | Находка | Приоритет |
|---|---|---|
| 1 | Run в состоянии `running` зависает навсегда, если его build больше никем не обслуживается [V] | P1 |
| 2 | Воркер падает на любом исключении psycopg, кроме `OperationalError` [V] | P1 |
| 3 | Нет удаления и retention для datasets, runs и artifacts. Без S3 всё хранится как `bytea` в Postgres [V] | P1 (shared) |
| 4 | Local-режим без CSRF-заголовка и без проверки `Host`: возможны CSRF и DNS-rebinding на `127.0.0.1:8765` [S] | P1 — проверить |
| 5 | VolAdjustedDCA в эталонном сценарии сравнения не совершает ни одной сделки: 4289 из 4289 заявок отклонены как `below_min_notional`. Отчёт выглядит как сравнение стратегий, но фактически вводит в заблуждение [V] | P1 (продукт) |
| 6 | Python-зависимости заданы диапазонами без lock-файла. Docker-образы не закреплены по digest. Нет SBOM, сканирования и релизов [V] | P2 |

**Готовность:**
- Однопользовательский локальный инструмент: готов.
- Небольшая команда в shared-режиме за reverse proxy: условно готов, после P1.
- Enterprise или мультитенантный SaaS: не готов. Нужны наблюдаемость, retention, HA и аудит.

---

## 2. Обзор проекта

| Слой | Технологии | Объём |
|---|---|---|
| `crates/qbt-engine` | Rust 2024; Polars 0.42 (только чтение CSV/Parquet); rayon; chrono | 23 файла; [backtest/mod.rs](../crates/qbt-engine/src/backtest/mod.rs) больше 1000 строк |
| `crates/qbt-report` | plotters 0.3 (SVG, нужен fontconfig) | 4 файла |
| `apps/cli` (`qbt`) | argh, xxhash, tracing | [cli/mod.rs](../apps/cli/src/cli/mod.rs) — 898 строк |
| `apps/platform` | FastAPI, uvicorn, psycopg 3 на чистом SQL, boto3 | [api.py](../apps/platform/api.py) около 636 строк, [worker.py](../apps/platform/worker.py) около 303 строк |
| `apps/web` | vanilla ES modules, без сборщика | [app.js](../apps/web/app.js) около 735 строк |
| `sdk/python`, `apps/mcp` | httpx, FastMCP (stdio) | около 235 и 170 строк |
| CI | [ci.yml](../.github/workflows/ci.yml), [compose.yml](../.github/workflows/compose.yml) | fmt, clippy, test, e2e, live-API, S3, compose-restore |

**Неявные архитектурные решения**, нигде не зафиксированные как ADR:
- **Только часовые бары.** Это зашито в engine: `bar_per_day = 24` и 30-дневные месяцы в [backtest/mod.rs](../crates/qbt-engine/src/backtest/mod.rs#L509-L512), а также `8760.0` в [L599](../crates/qbt-engine/src/backtest/mod.rs#L599). Повторено в API (`* 720`, [api.py](../apps/platform/api.py#L378)) и в web (`30 * 24`, [app.js](../apps/web/app.js#L502-L503)).
- **Воркер исполняет CLI как отдельный процесс.** Граница процесса служит изоляцией и способом закрепить версию: `build = sha256(binary)`.
- **Postgres одновременно очередь, каталог и blob-хранилище**, если S3 не настроен.

**Мёртвый или экспериментальный код:**
- `strategy/{dca,dip_dca,...}.rs` компилируются только под `#[cfg(test)]` и служат эталонными реализациями. Боевая логика — в [runtime.rs](../crates/qbt-engine/src/strategy/runtime.rs).
- Общий DSL (`RuleDocument`) парсится и валидируется, но в runtime исполняется только `BarRuleV1` (см. [runtime.rs](../crates/qbt-engine/src/strategy/runtime.rs#L208)).
- В [launch-checklist.md](launch-checklist.md) устарели пункты 3–4: `oos_series` в коде уже нет, `strategy_name` выставляется в [L439](../crates/qbt-engine/src/backtest/mod.rs#L439).

---

## 3. Текущая архитектура

```mermaid
flowchart LR
  subgraph Clients
    WEB[Web UI /ui vanilla JS]
    SDK[Python SDK]
    MCP[MCP server stdio]
    CLIU[CLI user]
  end
  subgraph Platform["apps/platform (Docker, network backend internal)"]
    API[FastAPI api.py<br/>1 uvicorn worker, limit 32]
    WRK[worker.py<br/>1 run at a time, poll 0.5s]
  end
  PG[(PostgreSQL 16<br/>queue + catalog + bytea blobs)]
  S3[(S3 optional<br/>immutable objects)]
  BIN[[qbt CLI binary<br/>engine + report]]
  BN[Binance klines<br/>manage_market_data.py]

  WEB & SDK & MCP -->|HTTP Basic / local no-auth| API
  CLIU --> BIN
  API -->|inspect-dataset, --manifest-only<br/>subprocess 30s| BIN
  API <--> PG
  API <--> S3
  WRK -->|claim FOR UPDATE SKIP LOCKED<br/>lease+heartbeat| PG
  WRK -->|run/replay subprocess, timeout 300s| BIN
  WRK -->|stage+publish in txn| S3
  BN -->|operator CLI| PG
```

### Компоненты и зависимости

```mermaid
flowchart TB
  cli[qbt-cli] --> report[qbt-report] --> engine[qbt-engine]
  cli --> engine
  engine --> polars[polars 0.42] & rayon & chrono
  report --> plotters[plotters 0.3 + fontconfig]
  platform[apps/platform] -. subprocess .-> cli
  sdk[sdk/python] -. HTTP .-> platform
  mcp[apps/mcp] -. HTTP .-> platform
  web[apps/web] -. HTTP .-> platform
```

Циклов нет, зависимости направлены корректно [V].

---

## 4. Критические потоки

```mermaid
sequenceDiagram
  participant C as Client
  participant A as API
  participant Q as Postgres
  participant W as Worker
  participant B as qbt CLI
  participant S as S3
  C->>A: POST /v1/datasets (≤8 MiB)
  A->>B: inspect-dataset (30s)
  A->>Q: advisory lock(project-quota) + INSERT (sha256 id)
  A->>S: put IfNoneMatch=* + read-back verify (inside txn/lock)
  C->>A: POST /v1/runs (+Idempotency-Key)
  A->>B: run --manifest-only (freeze spec, 30s)
  A->>Q: quota check + INSERT qbt_runs(state=queued, build)
  loop every 0.5s
    W->>Q: reconcile + claim (SKIP LOCKED, build match)
  end
  W->>B: run/replay (heartbeat renew each 1s, lease 30s)
  W->>S: stage artifacts (per-key advisory lock)
  W->>Q: lock_attempt + UPDATE succeeded + INSERT artifacts (one txn)
  C->>A: GET /v1/runs/{id} → artifacts → download / signed URL 60s
```

**Инварианты, подтверждённые кодом [V]:**
- Публикация возможна только при живой аренде: `expires_at > clock_timestamp()` проверяется под `FOR UPDATE` ([worker.py](../apps/platform/worker.py#L108-L114)).
- Отмена обнуляет `attempt`, после чего воркер теряет право публикации.
- Объекты в S3 неизменяемы (`IfNoneMatch="*"`). Ключи уникальны на каждую попытку.

---

## 5. Сильные стороны (не трогать)

1. **Детерминизм и воспроизводимость:**
   - SplitMix64 с явным seed;
   - ранжирование `total_cmp` с tie-break по trial id;
   - манифест хранит xxh3 баров и xxh3 бинарника, replay сверяет оба;
   - e2e сверяет SHA-256 ledger ([e2e_verify.sh](../scripts/e2e_verify.sh#L118)).
2. **Защита от look-ahead:** сигнал формируется на close, исполнение — на следующем open. Это закреплено в engine и задокументировано.
3. **Корректная очередь на Postgres:**
   - `SKIP LOCKED`;
   - fencing по UUID попытки;
   - аренда по часам БД, а не хоста;
   - лимит попыток против poison-задач (`MAX_ATTEMPTS = 3`).
4. **Безопасность по умолчанию:**
   - SQL только параметризованный (f-строки подставляют только константы);
   - нет `shell=True`;
   - токены сравниваются через `hmac.compare_digest` с фиктивным digest для несуществующих аккаунтов;
   - отчёты отдаются как `attachment`;
   - в web нет `innerHTML`;
   - контейнер read-only, `pids_limit`, не-root, сеть `backend` с `internal: true`, порт привязан к `127.0.0.1`.
5. **Миграции** под advisory-lock, в одной транзакции, проверены тестами со старых схем (`fixtures/pre_*.sql`).
6. **Бэкап и restore** задокументированы и проверяются в CI ([test_compose.py](../apps/platform/test_compose.py#L69-L72)).
7. **Аккуратная граница с S3:** ошибки SDK переупаковываются без утечки endpoint и учётных данных; таймауты 3/5 с.
8. **Метрики с явным «не определено»:** `null`/`N/A` вместо NaN, бесконечный profit factor обрабатывается отдельно.

Если менять что-то из перечисленного, то только с сохранением этих свойств.

---

## 6. Критические находки (с доказательствами)

### F-01 [V] Зависшие `running`-задачи для недеплоенного build — P1
- `claim` берёт только задачи своего `build` ([worker.py](../apps/platform/worker.py#L67-L72)).
- `exhausted` срабатывает только при `attempts >= 3`.
- `reconcile` обрабатывает только `state = 'queued'` ([worker.py](../apps/platform/worker.py#L92-L104)).

**Следствие.** После деплоя нового бинарника задача старого build в состоянии `running` с истёкшей арендой и `attempts < 3` висит бесконечно. Она занимает квоту `active_runs` и блокирует проект на 429.

### F-02 [V] Воркер завершается на неожиданных исключениях — P1
- `main` ловит только `OperationalError` ([worker.py](../apps/platform/worker.py#L292-L300)).
- `process` ловит `StorageError`, `TimeoutExpired`, `ValueError` и `OSError`.
- `IntegrityError`, `KeyError` и другие исключения убивают процесс.
- Частично это смягчено `restart: unless-stopped`, но вне Compose (CI, ручной запуск) воркер просто умирает.
- Отдельно: потеря аренды (`return False`) не логируется.

### F-03 [V] Нет retention и удаления — P1 для shared-режима, P2 для local
- В коде нет ни одного `DELETE` для `qbt_datasets`, `qbt_runs` и `qbt_artifacts`.
- Квоты не учитывают байты артефактов ([shared.py](../apps/platform/shared.py#L23-L27)).
- Без S3 артефакты пишутся как `bytea` в `qbt_artifacts.content` ([worker.py](../apps/platform/worker.py#L248-L251)).
- `qbt_workers` растёт на одну строку при каждом рестарте воркера: новый `uuid4` и никакой очистки.

**Следствие:** рост тома Postgres без ограничения и долгие `pg_dump`.

### F-04 [S] CSRF и DNS-rebinding в local-режиме — P1, сначала проверить
- `authorize_project` возвращает доступ до проверки `X-QBT-Request`, когда `account_id is None` ([projects.py](../apps/platform/projects.py#L77-L80)).
- CORS-middleware нет, `TrustedHostMiddleware` нет.

**Вектор 1 — CSRF.** Сторонняя страница отправляет `fetch(..., {mode: "no-cors", body: Blob})` без `Content-Type`. FastAPI парсит JSON-тело, если заголовок отсутствует. Так можно создать или отменить run. Эксплойт не воспроизводился. Эту атаку частично блокирует Private/Local Network Access в Chromium, в зависимости от версии.

**Вектор 2 — DNS-rebinding.** Он позволяет *читать* GET-ответы: датасеты, отчёты. Защита — проверка `Host`.

**Воздействие ограничено:** злоумышленник может запускать бэктесты и читать локальные исследования, но не выполнить код.

### F-05 [V] VolAdjustedDCA вводит в заблуждение в сценарии сравнения — P1 (продукт и корректность)
- Базовая сумма считается как `amount / 24.0` ([catalog.rs](../crates/qbt-engine/src/strategy/catalog.rs#L679)). При `--order-amount 10` это около $0.42, при множителе не больше 3 — не больше $1.25.
- Локальный прогон: 4289 записей ledger VolAdjustedDCA, **все** `below_min_notional`.
- Итог 1800.00, как у Cash. Это значение закреплено эталоном e2e ([e2e_verify.sh](../scripts/e2e_verify.sh#L112-L113)).

**Вывод.** Отчёт «сравнивает» стратегию, которая не торговала. README описывает такое поведение как намеренное. Но нет ни предупреждения в отчёте, ни валидации сочетания параметров.

### F-06 [V] `/v1/runs/validate` и подготовка spec запускают CLI без квоты — P2
- [api.py](../apps/platform/api.py#L505-L510) вызывает `freeze_run`, который запускает подпроцесс с таймаутом 30 с ([api.py](../apps/platform/api.py#L392)).
- `submit` тоже вызывает `freeze_run` **до** проверки квоты ([api.py](../apps/platform/api.py#L485-L493)).
- В API-контейнере 1 CPU и 512 MiB, до 32 параллельных запросов. Каждый запрос — это процесс CLI плюс до 8 MiB датасета. Риск OOM [S].

### F-07 [V] Нет пула соединений, частый polling — P2
- `connect()` открывает новое соединение на каждый вызов ([shared.py](../apps/platform/shared.py#L52-L53)).
- Простаивающий воркер делает `reconcile` и `claim` каждые 0.5 с, это около 4 соединений в секунду.
- Каждый HTTP-запрос открывает 2–3 соединения (`authenticate`, `authorize_project`, обработчик).
- `max_connections = 64` при одном API и одном воркере пока достаточно. При N воркерах это первый барьер.

### F-08 [V] Advisory-lock квоты удерживается на время сетевых операций S3 — P2
`store_dataset` берёт lock `project-quota`, затем делает `stage`: `put` плюс read-back ([api.py](../apps/platform/api.py#L289-L310), [object_storage.py](../apps/platform/object_storage.py#L171-L178)). В результате загрузки и сабмиты проекта сериализуются на латентности S3.

### F-09 [V] Нет индекса под `claim` и нет CHECK на `state` — P2
- Индексы: `history (project_id, created_at, id)`, частичный `(project_id) WHERE state IN (...)`, idempotency.
- Предикат `claim` (`build`, `state`, `expires_at`, `ORDER BY created_at`) по индексу не покрыт.
- `state text` без `CHECK` ([migrations.py](../apps/platform/migrations.py#L46)).

### F-10 [V] Supply chain и воспроизводимость — P2
- `requirements.txt` содержит только диапазоны (`fastapi>=0.115,<1` и т. п.). Lock-файла и хешей нет.
- `playwright` в CI не закреплён.
- Базовые образы — плавающие теги без digest.
- Actions закреплены `@v4` (тегом, а не SHA). Rust-тулчейн — `@stable` без `rust-toolchain.toml`.
- Нет SBOM, `cargo-deny`/`cargo-audit`, `pip-audit`, Dependabot, сканирования образов, подписи и тегов релизов. В checklist пункт 7 «`git tag v0.1.0`» не выполнен.

### F-11 [V] Наблюдаемость отсутствует — P2
- `logging.basicConfig` нигде не вызывается. В API нет логов, нет метрик, нет request-id.
- `/healthz` проверяет только `SELECT 1` ([api.py](../apps/platform/api.py#L229-L237)).

---

## 7. Детальная инженерная оценка

**Архитектура.**
- Модульный монолит с отдельным процессом-воркером — для этого масштаба правильный выбор. Брокер (Kafka, RabbitMQ) или Kubernetes-операторы *не нужны*: Postgres-очередь с `SKIP LOCKED` выдерживает тысячи задач в час.
- **Анти-паттерн слоёв.** `manage_market_data.py` импортирует `from api import store_dataset`. Это поднимает всё FastAPI-приложение и вызывает CLI ради каталога стратегий.
- **Data-слой бросает `HTTPException`** ([api.py](../apps/platform/api.py#L301-L304)).
- **Импорт `api.py` запускает подпроцесс** (`load_strategy_catalog` на уровне модуля, [api.py](../apps/platform/api.py#L48-L56)). Тестировать без бинарника нельзя.

**Качество кода.**
- **Rust:** в боевом коде engine почти нет `unwrap`, а встречающиеся защищены проверками; в CLI нет вообще. Ошибки обрабатываются через `anyhow` по всем крейтам, включая библиотечные. Для библиотеки это допустимо, но затрудняет программную обработку ошибок клиентами.
- **Длинные функции:**
  - `Backtester::run_with_runtime` ([backtest/mod.rs](../crates/qbt-engine/src/backtest/mod.rs#L301));
  - `SimulationOptions::resolve` ([cli/mod.rs](../apps/cli/src/cli/mod.rs#L333));
  - `simulate` в воркере (около 66 строк: запуск, polling, renew и kill в одной функции).
- **Дублирование констант** 720/24/30, лимита 8 MiB и regex меток (`manage_market_data.py`).

**Данные.**
- Целостность хорошая: составные FK `(project_id, dataset)`, CHECK взаимоисключения `bytea` и object.
- **Риск рассинхрона:** S3-объекты, загруженные до отката транзакции, остаются «сиротами», пока не запустят `manage_objects collect`. Это задокументировано, но не автоматизировано.
- **Квоты** считают `octet_length(csv)` сканом по проекту. На 100 датасетов это не проблема.

**CI/CD.**
- Пайплайн разумный: build → e2e с артефактом бинарника. Compose-проверка запускается только при изменениях стека и при этом всегда отдаёт required-check.
- **Недостатки:**
  - нет Python lint и typecheck (ruff, mypy);
  - Python-тесты — скрипты, а не pytest, без отчётов и параллелизма;
  - `cargo build --release` и `cargo test --release` дублируют компиляцию в разных профилях;
  - CD нет вовсе.

**Тестирование.**
- 85 Rust-тестов, golden e2e, live-тесты API: гонки cancel/publish, takeover fencing, изоляция проектов, 401/403/404/429, миграции, restore.
- **Пробелы:**
  - нет property-based и fuzz-тестов;
  - нет тестов SIGTERM, здоровья при падении БД, F-01 и local-CSRF;
  - зависимости тестов не объявлены: `httpx` нужен для `TestClient`, но его нет в [requirements.txt](../apps/platform/requirements.txt).

**Производительность.**
- **Базовая линия** ([benchmarks.md](benchmarks.md#L35-L44)): 5000 баров, single 0.059 с, comparison 0.105 с, walk-forward 0.045 с. Это smoke на dirty worktree, без SHA коммита и без памяти. Поиск «unmeasured».
- **Узкие места [V]:**
  - `rolling_vol` пересчитывается за O(period) на каждом баре;
  - walk-forward копирует окна через `to_vec()` ([backtest/mod.rs](../crates/qbt-engine/src/backtest/mod.rs#L545));
  - загрузка датасета целиком в память на трёх уровнях (API `bytearray`, `bytes`, файл).
- При лимите 8 MiB и часовых барах реальных проблем нет. Ограничивает пропускная способность воркера: **один** run за раз, таймаут 300 с.

**AI и MCP.**
- **Достаточно:** 8 инструментов; нет доступа к файловой системе и shell; HTTP только same-origin; запрет Basic по plain HTTP вне loopback; лимит артефакта 1 MiB.
- **Нет:**
  - annotations (`destructiveHint` для `cancel_run`);
  - маркировки недоверенного текста (`error`, CSV) для LLM;
  - бюджета на число `submit` за сессию.
- Действия низкорисковые (бэктесты, а не ордера), поэтому human-in-the-loop не обязателен. Лимит submit-ов на сессию стоит добавить.

**Developer experience.**
- Нет `CONTRIBUTING`, `SECURITY.md`, `CODEOWNERS`, pre-commit, `rust-toolchain.toml`, ADR и `CHANGELOG`.
- [.gitignore](../.gitignore) не покрывает `.e2e/`, `out/`, `*.egg-info` и `.venv`.
- `walk_forward_report.html` (1.8 KB) закоммичен в корень как побочный артефакт.
- Скрипты используют `python3` и `target/release/qbt` без `.exe`, на Windows ломаются.
- Расходится документация:
  - `QBT_PROJECT` в MCP против `QBT_PROJECT_ID` в SDK;
  - в README SDK не упомянут 429;
  - маркетинговое «data never leaves your machine» противоречит shared-режиму.

**Зависимости.**
- **Polars 0.42** — тяжёлая зависимость (debug-сборка около 4 GB) ради одного чтения CSV/Parquet с построчной конверсией ([data/mod.rs](../crates/qbt-engine/src/data/mod.rs#L176-L190)). У Polars частые ломающие изменения API, обновление дорогое. Альтернатива — `csv` плюс `parquet`/`arrow-rs`.
  - **Trade-off:** выигрыш в сборке и CI-времени; риск — расхождение парсинга, которое ловит golden-тест хешей баров.
- **plotters** с default features тянет fontconfig как системную зависимость Linux. Можно проверить `default-features = false` с `ab_glyph` и встроенным шрифтом [S].
- **Лицензии:** MIT для проекта. Аудит транзитивных лицензий не проводился: нужен `cargo-deny`.

---

## 8. Безопасность: лёгкая модель угроз

| Актив | Граница доверия | Угроза | Статус |
|---|---|---|---|
| Датасеты и отчёты проекта | Браузер → API | Межпроектный доступ | **Закрыто [V]**: фильтр `project_id` во всех запросах, FK, тесты изоляции |
| То же, local-режим | Чужой сайт → `127.0.0.1` | CSRF, DNS-rebinding (F-04) | **Риск [S]** |
| Токены аккаунтов | Клиент → API | Перебор, утечка по HTTP | 256 бит, сравнение константное. Нет rate-limit, TLS только через внешний proxy (по документации). SDK не запрещает HTTP [V] |
| CPU и память API | Аутентифицированный пользователь | DoS через validate и submit (F-06) | **Риск [S]** |
| Хост воркера | Пользовательское правило → CLI | RCE | Низкий: правило — данные (строгая Pydantic-схема), argv без shell [V] |
| Секреты БД и S3 | Процесс CLI | Наследует весь `os.environ` ([api.py](../apps/platform/api.py#L251), [worker.py](../apps/platform/worker.py#L183)) | Defense-in-depth, низкий: CLI — доверенный код |
| Отчёт HTML | Пользователь → браузер | XSS через метки | Метки ограничены regex, отдаются как attachment. Нет `nosniff` и CSP [V] |
| Signed URL | Ссылка у третьих лиц | Доступ после отзыва членства | Окно 60 с [V], приемлемо |
| LLM-агент | Артефакты → MCP → LLM | Prompt injection | Низкий: поля ограничены regex, текст в основном числовой [V] |
| Цепочка поставки | PyPI, crates.io, Docker Hub | Подмена зависимости (F-10) | **Риск [V]**: нет lock, хешей и digest |

**Подтверждённые уязвимости:** нет. **Требуют проверки:** F-04 и F-06.

**Регуляторика.** Персональных данных почти нет (только UUID аккаунтов). Аудит-лога действий (кто запустил или отменил run, кто изменил членство) нет. Для enterprise это потребуется.

---

## 9. Реестр технического долга

| ID | Описание | Где | Корень | Влияние | Severity | Усилие | Решение | Если отложить |
|---|---|---|---|---|---|---|---|---|
| TD-01 | Зависшие `running` без воркера своего build | `worker.reconcile` | Восстановление сделано только для queued | Блок квоты, «вечные» runs | High | S | Добавить в `reconcile` ветку `state='running' AND expires_at<=now` для build без живых воркеров | Деградация после каждого деплоя |
| TD-02 | Воркер падает на неожиданных исключениях | `worker.main` | Узкий `except` | Простой обработки | High | S | Ловить `Exception` в цикле, логировать с run_id; задачу оставлять до истечения аренды | Падения вне Compose |
| TD-03 | Нет retention, GC и квоты артефактов | БД, S3 | YAGNI на раннем этапе | Неограниченный рост, медленные бэкапы | High (shared) | M | `manage_retention.py`: TTL по runs, каскад artifacts, cron; квота байтов артефактов; чистка `qbt_workers` | Инцидент с диском |
| TD-04 | Local без CSRF-заголовка и проверки Host | `projects.py` | Предполагается доверенный loopback | Запись и чтение чужим сайтом | Medium [S] | S | Требовать `X-QBT-Request` всегда; `TrustedHostMiddleware(["127.0.0.1","localhost"])` в local | Тихий вектор атаки |
| TD-05 | VolAdjustedDCA без сделок в сравнении | `catalog.rs`, report | Семантика `/24` плюс `min_notional` | Неверные выводы пользователя | High (продукт) | S–M | Предупреждение в отчёте при 0 fills; валидация в `resolve`, если `max_order < min_notional` | Подрыв доверия к сравнению |
| TD-06 | CLI-процессы в API без лимита | `freeze_run` | Синхронная валидация через CLI | DoS и OOM API | Medium | S | Семафор (например, 2) на подпроцессы плюс rate-limit validate | Падения API под нагрузкой |
| TD-07 | Нет пула соединений, polling | `shared.connect`, воркер | Простота | Предел масштабирования | Medium | S–M | `psycopg_pool`; LISTEN/NOTIFY или backoff при простое | Упор в `max_connections` |
| TD-08 | Lock квоты держится на I/O S3 | `store_dataset` | Порядок операций | Сериализация проекта | Medium | M | Загрузка в S3 до lock (ключ уникален), под lock только проверка и INSERT, проигравший объект забирает GC | Латентность загрузок |
| TD-09 | Нет индекса claim и CHECK state | `migrations.py` | Эволюционная схема | Seq scan на больших таблицах | Low–Med | S | Миграция 8: `CHECK (state IN ...)` с `NOT VALID` → `VALIDATE`, частичный индекс `(build, created_at, id) WHERE state IN ('queued','running')` | Медленный claim при 10⁶ runs |
| TD-10 | Невоспроизводимые Python-сборки и supply chain | requirements, Dockerfile, CI | Нет lock-процесса | Неожиданные поломки, CVE | Medium | M | `uv pip compile --generate-hashes`; digest образов; Dependabot; `cargo-deny`, `pip-audit`, Trivy; SHA-пины actions | Ломающиеся сборки |
| TD-11 | Нет наблюдаемости | платформа | — | Слепая эксплуатация | Medium | M | JSON-логи с run_id и request_id, `/metrics` (очередь, длительности, ошибки по `error_class`), `/readyz` | Долгий MTTR |
| TD-12 | Захардкоженная часовая частота (24, 30, 720, 8760) в 3 слоях | engine, API, web | Решение MVP | Блокирует QBT-03 (timeframes) | Medium | M | Один источник: `timeframe` из `inspect-dataset` и catalog; API и web берут оттуда | Дрейф правил между слоями |
| TD-13 | Слои платформы перемешаны | `manage_market_data` → `api` | Переиспользование «по пути» | Хрупкие CLI-утилиты | Low | S | Вынести `store_dataset` в `datasets.py`; доменные исключения → HTTP в API | Трудно тестировать |
| TD-14 | Тесты-скрипты без pytest, неучтённые test-deps | `apps/platform/test_*.py` | Эволюция | Нет отчётов и селекции | Low–Med | M | pytest с маркерами `db`, `s3`, `browser`; `requirements-dev.txt` | Медленный CI, хуже DX |
| TD-15 | Polars ради только I/O | engine | Ранний выбор | Сборка ~4 GB, дорогие апгрейды | Low–Med | M–L | `csv` + `arrow`/`parquet`; golden-хеш баров как приёмочный тест | Медленный CI и dev-цикл |
| TD-16 | Нет релизного процесса | CI | Не дошли | Нет версий бинарника | Medium | M | Workflow по тегу: сборка, SBOM (`cargo cyclonedx`/syft), подпись (cosign, provenance), GitHub Release | Нельзя честно сослаться на build |
| TD-17 | Гигиена репозитория и устаревшие документы | `.gitignore`, `walk_forward_report.html`, checklist, маркетинг | — | Путаница | Low | S | Обновить `.gitignore`, удалить артефакт из корня, актуализировать checklist и формулировки | Мелкие ошибки |

**Намеренный долг:** часовая частота, один воркер, Postgres как blob-хранилище (по умолчанию). **Случайная сложность:** TD-08, TD-13 и дублирование констант.

---

## 10. Scorecard зрелости архитектуры (0–10)

| Измерение | Балл | Почему / чего не хватает до более высокого балла |
|---|---|---|
| Архитектура | 7 | Чистые границы и направление зависимостей, уместный монолит. Минус: смешение слоёв в платформе, частота захардкожена в трёх слоях |
| Качество кода | 7 | Строгая валидация, мало `unwrap`, fmt и clippy `-D warnings`. Минус: длинные функции, дубли констант, нет Python lint |
| Безопасность | 6 | Изоляция проектов, параметризованный SQL, hardening контейнера. Минус: F-04, F-06, нет security headers, supply chain |
| Надёжность | 6 | Аренды и fencing образцовые. Минус: F-01, F-02, нет пула, у API нет `statement_timeout` |
| Масштабируемость | 5 | Горизонтально за счёт числа воркеров. Минус: один run на воркер, polling, нет retention |
| Производительность | 6 | Быстро на целевых объёмах (smoke 0.06–0.1 с на 5k баров). Нет нагрузочных тестов API и измерений поиска |
| Тестирование | 7 | Golden-хеши, гонки, restore, изоляция. Минус: нет property и fuzz, нет pytest, есть пробелы (F-01, SIGTERM) |
| CI/CD | 5 | Хороший CI, CD нет совсем, нет security-gates и SBOM |
| Наблюдаемость | 2 | Почти отсутствует |
| Инфраструктура | 6 | Compose с лимитами, healthcheck, read-only. Нет IaC для облака, нет HA для Postgres |
| Сопровождаемость | 6 | Понятная структура. Минус: CLI-модуль на 898 строк, нет ADR и CODEOWNERS |
| Developer experience | 5 | Документированные команды. Минус: скрипты под Linux, тяжёлая сборка, нет pre-commit и toolchain-файла |
| Документация | 7 | Подробные README и architecture. Минус: дрейф (SDK, MCP, checklist, маркетинг) |
| Эффективность затрат | 7 | Минимальный стек. Минус: CI собирает два профиля, Polars |
| Production readiness (local и small-team) | 6 | После P1 — 7–8 |
| Enterprise readiness | 3 | Нет SSO/RBAC, аудита, HA, наблюдаемости и retention |
| Kubernetes readiness | unknown | Манифестов нет. Процессы stateless (кроме Postgres), есть SIGTERM — предпосылки хорошие |

---

## 11. Приоритизированный backlog

| Приоритет | Задача | TD | Критерий приёмки |
|---|---|---|---|
| P1 | Восстановление stranded `running` | TD-01 | Тест: run (`running`, чужой build, истёкшая аренда, без воркера) → `failed/build_unavailable` за `3×lease` |
| P1 | Устойчивый цикл воркера и логирование потери аренды | TD-02 | Тест: инъекция `IntegrityError` → воркер жив, run повторён или упал по лимиту попыток |
| P1 | CSRF и Host в local-режиме | TD-04 | Тест: POST без `X-QBT-Request` → 403; `Host: evil.test` → 400. Web и SDK по-прежнему работают |
| P1 | Предупреждение и валидация для «нулевых» стратегий | TD-05 | Отчёт и summary показывают `warnings: ["no fills: all orders below min_notional"]`. Golden-хеш ledger не меняется |
| P1 | Retention и GC (shared) | TD-03 | Команда удаляет runs старше N дней каскадно; квота байтов артефактов; `qbt_workers` старше 1 дня удаляются |
| P2 | Семафор на CLI-подпроцессы в API | TD-06 | 50 параллельных validate → API жив, лишние получают 429 или 503 |
| P2 | Пул соединений и backoff при простое | TD-07 | Простаивающий воркер — 0 новых соединений в секунду |
| P2 | Миграция 8: CHECK и индекс claim | TD-09 | `EXPLAIN` claim использует индекс; миграция проверена на дампе |
| P2 | Supply chain: lock, digest, Dependabot, deny/audit, Trivy | TD-10 | CI падает на known CVE high и на отсутствии хешей |
| P2 | Логи, метрики, `/readyz` | TD-11 | Метрики `qbt_queue_depth`, `qbt_run_duration_seconds`, `qbt_runs_total{state,error_class}` |
| P2 | Release workflow с SBOM и подписью | TD-16 | Тег `v*` → бинарники, SBOM и attestation |
| P2 | pytest, ruff, mypy для платформы | TD-14 | Отдельная CI-джоба менее 2 мин без сервисов |
| P3 | Lock квоты вне I/O S3 | TD-08 | p95 загрузки не зависит от параллельных загрузок проекта |
| P3 | Единый источник частоты | TD-12 | Нет литералов 720 и 24 вне engine |
| P3 | Разбиение `cli/mod.rs` и `backtest/mod.rs` | — | Файлы меньше 600 строк, байт-идентичность артефактов |
| P3 | Оценка замены Polars | TD-15 | Сборка и CI быстрее не меньше чем на 30 %, хеши баров идентичны на всех fixtures |
| P3 | Гигиена репозитория и документации | TD-17 | — |

---

## 12. Целевая архитектура (эволюция, а не переписывание)

```mermaid
flowchart LR
  subgraph Edge
    RP[Reverse proxy TLS<br/>rate-limit, security headers]
  end
  subgraph Platform
    API[FastAPI<br/>TrustedHost + CSRF always<br/>CLI semaphore, psycopg_pool<br/>/metrics /readyz JSON logs]
    W1[Worker xN<br/>pool + LISTEN/NOTIFY<br/>catch-all loop]
    MAINT[Maintenance cron<br/>retention + object GC + worker GC]
  end
  PG[(Postgres<br/>catalog + queue<br/>CHECK state, claim index)]
  S3[(S3 default in shared mode<br/>versioned bucket)]
  OBS[(Prometheus/OTel<br/>alerts)]
  BIN[[qbt CLI<br/>signed release + SBOM]]
  RP --> API
  API --> PG & S3
  W1 --> PG & S3
  W1 --> BIN
  API --> BIN
  MAINT --> PG & S3
  API & W1 -.metrics/logs.-> OBS
```

**Чего сознательно не предлагается:**
- **Брокер сообщений:** Postgres-очередь закрывает задачу.
- **Микросервисы:** нет независимых команд и нагрузок.
- **Kubernetes:** до появления реального требования к HA. Перенос возможен без переписывания.
- **Переписывание web на фреймворк:** 735 строк vanilla JS без XSS-синков — нормальное состояние.

---

## 13. Стратегия миграции

1. **Миграции схемы:** только аддитивные, через существующий механизм `MIGRATIONS`.
   - CHECK: `ADD CONSTRAINT ... NOT VALID`, затем `VALIDATE`.
   - Индекс: `CREATE INDEX CONCURRENTLY` вне транзакции. Для этого нужна отдельная ветка в `apply_migrations` — учесть.
2. **Изменения воркера:** совместимы со старыми строками. Rolling-деплой безопасен: аренды и fencing уже есть.
3. **CSRF в local:** web и SDK уже шлют `X-QBT-Request`; MCP шлёт его на не-GET. Сначала сделать warning-only за флагом `QBT_LOCAL_CSRF=warn|enforce`, затем enforce.
4. **Retention:** по умолчанию выключен (TTL не задан). Включается явно; dry-run печатает план.
5. **Замена Polars** (если будет решено): за feature-флагом, двойное чтение в тестах с сравнением xxh3 баров.

**Откат:** для каждого пункта — откат образа. Миграции аддитивны, поэтому старый код с новой схемой работает.

---

## 14. Roadmap и критический путь

```mermaid
flowchart LR
  subgraph "1 Immediate"
    A1[TD-01 stranded running] --> A2[TD-02 worker loop]
    A3[TD-04 CSRF/Host]
    A4[TD-05 zero-fill warning]
  end
  subgraph "2 Quick wins"
    B1[TD-06 CLI semaphore]
    B2[TD-17 hygiene/docs]
    B3[TD-09 migration 8]
  end
  subgraph "3 Short-term"
    C1[TD-11 logs/metrics] --> C2[alerts/runbook]
    C3[TD-10 supply chain] --> C4[TD-16 release+SBOM]
    C5[TD-14 pytest/ruff]
  end
  subgraph "4 Medium-term"
    D1[TD-03 retention/GC]
    D2[TD-07 pool+NOTIFY]
    D3[TD-08 quota lock]
    D4[TD-12 timeframe source]
  end
  subgraph "5 Long-term"
    E1[TD-15 Polars eval]
    E2[Audit log, SSO]
    E3[HA Postgres / K8s if needed]
  end
  A2 --> C1
  B3 --> D2
  C3 --> C4
  D4 --> E1
```

- **Параллельно можно вести:** A1–A2 (воркер), A3 (auth), A4 (engine и report), B2, C3.
- **Критический путь к shared-production:** A1 → A2 → C1 → D1.

---

## 15. План тестирования и валидации

**Регрессия, которую нельзя нарушить:** байт-идентичность ledger, summary, equity и report.json против бинарника `develop` (эталон в e2e).

**Недостающие сценарии:**
- **Воркер:**
  - stranded `running` чужого build;
  - инъекция `IntegrityError` и `KeyError`;
  - SIGTERM во время `finish` (транзакция откатывается, run переисполняется);
  - потеря БД во время heartbeat.
- **API:**
  - local POST без заголовка;
  - чужой `Host`;
  - 50 параллельных validate;
  - `/healthz` при недоступной БД;
  - заголовок `nosniff` на артефактах.
- **Property-based:**
  - **proptest** для engine: для любых валидных баров `cash ≥ 0`, `position ≥ 0`, сумма fills не превышает daily-limit за UTC-день, equity конечна, а fill всегда на баре `i+1` относительно сигнала на `i`;
  - метрики при константной equity — `None`;
  - DSL: roundtrip `parse(serialize(x)) == x`.
- **Hypothesis** для платформы: `option_flags` никогда не порождает аргумент, начинающийся с `--`, из пользовательских значений; Pydantic-схема и catalog согласованы.
- **Fuzzing:** `cargo-fuzz` на `PriceSeries::from_csv` и `from_parquet`, а также на парсер DSL. Здесь недоверенные байты встречаются с нативным кодом Polars.
- **Мутационное тестирование:** `cargo-mutants` на `metrics/` и `backtest/execution.rs` — найдёт непокрытые ветки в денежной логике.
- **Нагрузка:** k6 или locust на submit и status; `bench.py` с записью SHA коммита и памяти (Linux runner).
- **Хаос:** `docker compose kill -s SIGKILL worker` в середине run → повтор и ровно одна публикация (частично уже есть в `test_worker_recovery.py`).

---

## 16. Открытые вопросы

1. Используется ли shared-режим реально, и где развёрнут? От этого зависит, переводить ли F-03 и F-11 в P1.
2. Работает ли F-04 на используемых браузерах? Нужна ручная проверка: страница с `fetch` no-cors и Blob на `127.0.0.1:8765/v1/runs`.
3. Поведение VolAdjustedDCA (F-05): это осознанная семантика? Если да — нужно только предупреждение. Если нет — нужно менять sizing, а это ломает golden-хеши и требует нового baseline.
4. Целевой SLA: сколько параллельных run и пользователей? Без этого масштабирование оценено качественно.
5. Включена ли branch protection на `develop` и `master`? Из репозитория не видно.
6. Что не удалось проверить: результаты Python-тестов (нужны сервисы), `clippy` локально, наличие CVE (не было `cargo audit` и `pip-audit`), сборку Docker, транзитивные лицензии.

---

## 17. Самопроверка рекомендаций

- **Пул соединений против простоты.** При одном API и одном воркере выигрыш мал. Делать вместе с ростом числа воркеров, а не раньше.
- **LISTEN/NOTIFY** добавляет состояние соединения. Простой backoff при простое (0.5 → 5 с) даёт 80 % эффекта — начать с него.
- **Замена Polars** рискованна для детерминизма парсинга. Оправдана только при измеренном выигрыше CI и DX; golden-хеш баров обязателен.
- **Retention** — потенциальная потеря данных. Делать только opt-in, с dry-run и после проверенного бэкапа.
- **CSRF enforce в local** может сломать сторонние скрипты пользователей, которые шлют POST без заголовка. Поэтому сначала режим `warn`.
- **Противоречий между рекомендациями нет.** TD-08 (загрузка в S3 до lock) опирается на существующий GC «сирот» — он уже есть (`manage_objects collect`).

---

## 18. Итоговая оценка готовности

| Сценарий | Вердикт |
|---|---|
| Локальный однопользовательский инструмент (CLI и Compose) | **Готов.** Ядро корректно и воспроизводимо, тесты зелёные (85/85) |
| Small-team, shared-режим за TLS-прокси | **Условно готов** после TD-01, TD-02, TD-04 и TD-11 (базовые логи), и при регулярном бэкапе |
| Публичный SaaS или enterprise | **Не готов.** Нужны retention и квоты на всё, наблюдаемость с алертами, audit log, SSO и RBAC, HA Postgres, release и supply-chain контроль, нагрузочные тесты |

Главное, что стоит сохранить: модель аренды и fencing, детерминизм с golden-хешами, content addressing и строгую валидацию на границах. Это лучшая часть проекта. Улучшения лучше строить вокруг этих свойств, а не вместо них.
