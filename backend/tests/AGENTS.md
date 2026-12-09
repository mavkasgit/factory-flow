# Backend Tests (pytest)

Каноническое руководство по pytest в KTM-2000. Стек: **pytest**, **pytest-xdist**, **pytest-testmon**.

## Изоляция базы данных (run-DB + module schema)

Запуск всегда идёт через launcher `scripts/test-run.ps1`, который **владеет
жизненным циклом run-DB**:

1. Генерирует `RUN_ID` (12 hex), создаёт **`ktm2000_test_<runid>`**, выставляет
   `TEST_RUN_ID` / `TEST_DB_NAME` / `TEST_DATABASE_URL`.
2. Запускает pytest и в `finally` **гарантированно дропает только свою БД**.

Каждый запуск получает собственную БД; параллельные прогоны не видят и не
удаляют чужие БД. `conftest.py` run-DB **не создаёт и не удаляет** — только
подключается к той, что дал launcher.

> При нескольких параллельных агентах задавайте `PYTEST_NUM_WORKERS` (например
> `4`) — иначе каждый `-n auto` захватит все ядра. Изоляция гарантируется
> архитектурой; лимит воркеров защищает саму машину от перегрузки.

Интерпретатор прогона: `TEST_PYTHON` (явный override) → `backend/.venv`
(источник правды проекта, пересобран на Python 3.12, тикет #252) → `python`
из `PATH`. launcher проверяет, что выбранный интерпретатор запускается, и
печатает его в шапке прогона.

Параллельный прогон идёт с `--dist loadfile`: **модуль целиком одному
воркеру**. Это не косметика, а следствие изоляции «схема на модуль»: при
дефолтном `--dist load` тесты одного модуля разъезжаются по воркерам, и
`Base.metadata.create_all()` для модуля выполняется на каждом из них. Замер
(3+3 прогона, чередование, `PYTEST_NUM_WORKERS=4`): `load` — 370.7 / 372.2 /
367.7s, `loadfile` — 259.4 / 256.6 / 256.3s (**−31%**), сумма `setup`
327s → 287s, результаты идентичны (`1945 passed`). Свой `--dist` в аргументах
имеет приоритет над этим дефолтом.

CI (`.github/workflows/backend-tests.yml`) гоняет полный набор тем же способом:
`-n 4 --dist loadfile`, coverage воркеров сводится через `COVERAGE_PROCESS_START`.
Для ручного замера стены CI там есть `workflow_dispatch.pytest_mode`
(`parallel` — боевой, `serial` — без xdist): чередование 2+2 запускает **человек
с правами администратора репозитория**, агент такие прогоны не инициирует.
Локальный A/B среза C (2026-11-23) — в
[`docs/night/tickets/T-20261123-C-378.md`](../../docs/night/tickets/T-20261123-C-378.md);
его цифры — локальные и не являются CI-результатом.

Внутри run-DB:

1. **Схема на модуль**: одна схема `t_<uuid8>` на модуль,
   `Base.metadata.create_all()` при старте модуля. В launcher-режиме схема
   **не дропается** (run-DB падает целиком в `finally` launcher'а;
   per-module `DROP SCHEMA CASCADE` ≈ 0.25s × модуль — чистые расходы).
   В ручном режиме на статичной `ktm2000_test` схема дропается в teardown,
   чтобы не копилась.
2. **Стратегия — на тест.** По умолчанию `Transaction`: тест идёт в одной
   транзакции, `commit()` кода под тестом становится SAVEPOINT, по завершении —
   `rollback`. У коммитящих пакетов (`TRUNCATION`/`DELETION`) данные
   действительно коммитятся, поэтому после **каждого** теста пакета
   autouse-фикстура `cleaner_reset` возвращает базовую линию:
   `TRUNCATE … RESTART IDENTITY CASCADE` (или `DELETE` + сброс
   последовательностей). Маркер `usefixtures` не нужен и не является
   способом включить уборку.
3. **`system_user` с `id = 1` — только у `Transaction`.** Перед каждым таким
   тестом сбрасывается sequence пользователей и создаётся `system_user`.
   Коммитящие пакеты не получают ни SAVEPOINT, ни `system_user`: они создают
   нужных им пользователей сами.

### Cleaner: один на пакет, `cleaner.session()` вместо ручных транзакций

Изоляцию владеет [`dbcleaner.py`](dbcleaner.py) — порт
[mokevnin/dbcleaner](https://github.com/mokevnin/dbcleaner). Один `Cleaner`
на модуль строит базовую линию (`setup` = схема, enum-типы, `create_all`,
триггеры) и выдаёт сессии.

- **Тест, который трогает базу, берёт сессию у Cleaner'а** —
  `async with cleaner.session() as db` (или фикстуры `session`/`client`,
  которые уже это делают). Свою транзакцию `await conn.begin()` для изоляции
  не открывать: это работа Cleaner'а, и вторая транзакция ломает вложенные
  `commit()` приложения.
- Стратегия по умолчанию — `Transaction` (откат всего теста). Пакет
  объявляет другую строкой `DB_STRATEGY = dbcleaner.STRATEGY_…` на уровне
  модуля, и только если код под тестом ходит в базу **своим соединением**
  (второй пул, отдельный процесс, `LISTEN/NOTIFY`), — тогда `TRUNCATION`
  (или `DELETION`, если `TRUNCATE` недоступен). `STRATEGY_NULL` — для
  среза, закоммиченного один раз на модуль (демо-сидер).
- После теста коммитящую стратегию откатывает **autouse**-фикстура
  `cleaner_reset`: объявить `DB_STRATEGY` достаточно, отдельный
  `pytest.mark.usefixtures("cleaner_reset")` не нужен. Ручные
  `_cleanup()`-простыни с `DELETE` по списку таблиц больше не нужны:
  `TRUNCATE … RESTART IDENTITY CASCADE` возвращает и данные, и
  последовательности, а `Deletion` (там, где `TRUNCATE` недоступен) после
  `DELETE` сбрасывает последовательности удалённых таблиц.
- **Guard на имя базы** сравнивает маркер как токен, а не подстроку:
  `ktm2000_test`, `app_e2e`, `scratch_pad` проходят, а `latest`, `contest`
  и `attest` — нет. Ослаблять его нельзя: промах DSN иначе вычистит чужую
  базу.
- Контракт самого Cleaner'а (guard, `Truncation`, `Deletion`, `Null`) покрыт
  [`test_dbcleaner.py`](test_dbcleaner.py); `Transaction` — ещё и
  [`test_hybrid_db_isolation.py`](test_hybrid_db_isolation.py).

Режим: `PYTEST_DB_MODE=hybrid` (единственный поддерживаемый).

### Контракт `TEST_DATABASE_URL`

- **Установлен (launcher)**: имя БД обязано матчить `^ktm2000_test_[0-9a-f]{12}$`,
  иначе pytest падает до старта.
- **Не установлен (ручная отладка)**: разрешён только **serial** pytest на
  статичной `ktm2000_test`; параллельный `pytest -n auto` без launcher — ошибка.

### Storage-каталог тестов

Тесты пишут файлы только в `%TEMP%\ktm2000_pytest_storage_<TEST_RUN_ID>_<worker>`
(`conftest.py` выставляет `STORAGE_ROOT` до импорта приложения). Каталог **свой
у каждого прогона и у каждого воркера xdist** (`gw0`, без xdist — `solo`) и
удаляется по завершении — параллельные прогоны и соседние воркеры не делят
файлы, мусор не копится.

### Проверка нестабильности (flaky)

Правка, которая может задеть тайминги, изоляцию или порядок, проверяется серией
прогонов, а не одним. Рецепт, которым пользовались при замерах (Windows,
`PYTEST_NUM_WORKERS=4`):

```bash
for i in 1 2 3 4 5; do
  PYTEST_NUM_WORKERS=4 npm run test:pytest -- -q --durations=0 \
    > "logs/flaky-$i.log" 2>&1
done
grep -h "^FAILED" logs/flaky-*.log | sort | uniq -c   # один и тот же набор?
grep -h "passed" logs/flaky-*.log | tail -5           # число тестов не плывёт?
```

Признак стабильности — **одинаковый набор `FAILED` и одинаковое число
`passed`** во всех прогонах; разброс wall time в пределах ~±7% — это шум машины
(dev-стек, антивирус, планировщик), а не флейк. Замер 2026-10-01: 5 прогонов
baseline и 3 прогона после правок — наборы совпали полностью.

Пара «прогон без правок и прогон с правкой» сравнивается по числам, а не по
ощущению: `--durations=0` даёт и самые медленные тесты, и суммы фаз
(`call`/`setup`/`teardown`).

### Orphan cleanup

Run-DB, осиротевшая из-за убитого прогона, убирается отдельной командой
(`npm run test:db:cleanup`, TTL 24h) — та же команда по TTL убирает и старые
каталоги storage тестов (`ktm2000_pytest_storage*` в `%TEMP%`), оставшиеся от
прерванных прогонов. В обычный прогон cleanup не встроен.
БД, оставленная прогоном с `--keep-db` (для разбора падения), сохраняет
owner-строку — её убирает либо `python scripts/test-db.py drop <db>` сразу,
либо тот же TTL-cleanup потом.

Базы миграционных тестов (`ktm_mig_<10 hex>`) создаются helper'ом
[`helpers/mig_db.py`](helpers/mig_db.py) — `create_migration_db()` /
`drop_migration_db()` — и получают owner-строку в той же таблице, что run-DB
(DDL и вывод `run_id` — `scripts/test_db_owner.py`). Поэтому `cleanup` по TTL
убирает и осиротевшие `ktm_mig_*`, а `python scripts/test-db.py drop
ktm_mig_<10 hex>` работает **без** `--force`. Сам `--force` остался для
легаси-баз без owner-строки (отказывает, если у базы есть активные соединения,
и на служебных именах `postgres`/`template0`/`template1`).

Подробности реализации: [`conftest.py`](conftest.py), [`scripts/test-run.ps1`](../../scripts/test-run.ps1).

## Правила написания тестов

- **Динамические ID** — не полагайтесь на `id = 1, 2, 3`; читайте `product.id`, `task.id` из объекта.

- **Изоляция базы** — сессию берём у Cleaner'а (`async with cleaner.session() as db`); руками транзакцию для изоляции теста не открываем. `session.commit()` в тесте фиксирует только savepoint, не основную транзакцию (стратегия `Transaction`).

- **Исключение — миграционные пакеты** (`test_migrations.py`, `test_hanger_norm_key_migration_218.py`): они гоняют alembic на своей базе `ktm_mig_*` и открывают транзакции сами. Это роль `ScratchDatabase` (своя база на проверку), а не изоляция теста.

- **Не мутируйте module-scope данные** — общие фикстуры `scope="module"` только для чтения.

- **Integrity helper** — после Transfer/StockTransaction:

  ```python
  from tests.test_integrity_invariants import assert_no_invariants_violations
  await assert_no_invariants_violations(session, context="your-context")
  ```

## Тесты на файлах заказчика (вне репозитория)

`test_plan_import_real_february_sheet.py` разбирает настоящий лист «План февраль
26 02» из файла `data/fixtures/01-09.2026_01_Упаковочная карта (план РП).xlsx.xls`.
Файл не в git (`.gitignore`, данные заказчика ~2,2 МБ) — в CI и в чужом worktree
такой тест **скипается с явной причиной**, а не притворяется зелёным.

Где взять файл: хранилище импорта `<STORAGE_ROOT>/imports/<sha256>.xls` или
`GET /api/imports/files/{file_id}/download`. С #288 этот лист — **защищённый
оригинал** (`app/services/import_pinned.py`): его байтов не касается ни одна
автоматическая ветка (`db:seed --force`, «Очистить», TRUNCATE,
`db:snapshot restore`, фоновая уборка сирот), а строку `import_files` под ним
возвращает штатный `npm run db:seed` — поэтому «Скачать» работает по `file_id`
и полагаться на перебор каталога не нужно. Путь переопределяется переменной
окружения `KTM_PLAN_FIXTURE_XLS` (в PowerShell задавать через переменную, не
подставлять в аргументы — в пути кириллица).

Правила:

- Каждый такой тест обязан иметь **синтетического дублёра**, который работает в
  CI без файла. Здесь это сторож правила #279 в `test_excel_import.py`.
- Красный прогон живёт только на машине владельца фикстуры, поэтому **полный
  прогон на машине с фикстурой обязателен перед закрытием тикета**, которому
  принадлежит правка (#330 — пример: ожидание устарело после #312, CI его не видел).

## Команды (из корня проекта)

| Команда | Назначение |
|---------|------------|
| `npm run test:pytest` | Параллельный прогон без `slow`-тестов (по умолчанию; замер ~4.5 мин при `PYTEST_NUM_WORKERS=4`, 2026-10-01, сделан на полном наборе — без slow быстрее) |
| `npm run test:pytest:full` | Полный прогон в один поток (включая `slow`) |
| `npm run test:pytest:mon` | Только изменённые тесты (testmon) |
| `npm run test:pytest:lf` | Только упавшие в прошлый раз |
| `npm run test:db:cleanup` | Уборка orphan run-DB по TTL (24h) |
| `npm run test:hygiene` | Report-only отчёт по мёртвым импортам в тестах (`scripts/check-test-imports.py`, без линтера) |

### Slow-тесты (маркер `slow`)

Девять интеграционных тестов демо-сидера в `test_packing_plan_demo_seeder.py`
(см. T-0001) помечены `@pytest.mark.slow`. Дефолтные режимы
лаунчера (`test:pytest`, `:mon`, `:lf`) добавляют `-m "not slow"`; `--full` и
CI гоняют полный набор. Маркер регистрирован в `pytest.ini`.

- Свой `-m` от вызывающего **побеждает**: launcher фильтр не добавляет.
- Тест требует полного набора: `npm run test:pytest:full -- tests/test_packing_plan_demo_seeder.py`
  или `npm run test:pytest -- -m slow`.
- Новый тяжёлый тест (>30s по `--durations`) получает `slow` и освобождает
  дефолтный прогон; решение о маркере — по замеру, не по ощущению.

Отдельный тест через launcher (изолированная БД):
`npm run test:pytest -- -k shopflow`

Отладка вручную (serial, общая статичная БД, без изоляции):

```bash
npm run test:db:up && npm run test:db:wait
cd backend
pytest -v -k shopfloor
pytest tests/test_shopfloor_api.py::test_shopfloor_over_issue_rejected -v
```

> [!WARNING]
> На Windows не используйте пайплайны `2>&1 | head` — символ `2` может быть воспринят pytest как путь к файлу. Перенаправляйте в файл: `pytest tests/ -v > out.txt 2>&1`.

Профилирование: `backend/pytest.ini` выводит 10 самых медленных тестов (`--durations=10`).
