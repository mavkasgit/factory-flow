# AGENTS.md — KTM-2000

Bootstrap-инструкции для AI-агентов. Детали — в `docs/` и вложенных `AGENTS.md`.

## Проект

Локальная MES-система: планирование, shopfloor, stock ledger, импорт Excel.
Стек: Python 3.14 / FastAPI / SQLAlchemy async / React 18.3 / PostgreSQL 15 (Docker).

## Команды (из корня)

```bash
npm run dev                    # Postgres + migrate + backend :8012 + frontend :5172
npm run db:makemigrate -- "…"  # Новая миграция Alembic
npm run db:migrate             # Применить миграции
npm run db:seed                # Справочники (участки, маршруты, шаблоны импорта)
npm run db:seed:packing-demo   # Демо-доска «Участков»: три плана (упаковочный, подготовительный, ламинации) на семи участках, пред-сид сырья и готовой продукции, парные артикулы, их непарный вариант и незакрытые позиции + дневные планы
npm run db:snapshot -- dump <label> / restore <name>   # Слепок dev-БД в KTM_BACKUP_ROOT/snapshots (вне data/)
npm run db:sql -- "select …"       # SQL к dev-БД (DSN из .env.dev), одна команда за вызов
npm run imports:sweep        # Ручная уборка сирот в imports/ (файлы без строки import_files старше порога 24ч; фоновый планировщик выключен на e2e — .env.e2e)
npm run test:pytest            # Тесты backend (параллельно, дефолт; slow пропускаются)
npm run test:pytest:full       # Полный прогон в один поток
npm run test:pytest:mon        # Только изменённые тесты
npm run test:pytest:lf         # Только упавшие тесты
npm run test:e2e              # Playwright на ОТДЕЛЬНОМ стенде: БД — клон шаблона ktm2000_e2e_template (Postgres :5441), порты — свободные, каждый прогон свои
npm run test:db:cleanup        # Уборка осиротевших тестовых БД (TTL 24h)
npm run doctor                 # Предпроверка дерева: GO/NO-GO (ветка, env, .venv, порты, индекс, хуки)
npm run gate:fast              # Быстрые шаги гейта (в CI зовут `npm run gate -- --strict`)
npm run gate                   # gate:fast + тесты + data-шаги (data может быть not-checked)
npm run gate:data              # Только шаги на живой прод-БД и storage (реестр и обзоры каталога)
npm run bundle:update          # Осознанно поднять порог начального пакета (шаг frontend-build)
npm run prove-checks           # Показать, что каждый шаг гейта умеет падать (красный ход, #357); read-only
npm run prove-checks -- --record  # То же + обновить даты в журнале доказательств (осознанно)
npm run verify:sync            # Сверка shared-файлов из scripts/sync-manifest.json с ../hrms (baseline + known)
npm run docs:reviews           # HTML-обзоры каталога в data/reviews: изображения, спорные алиасы и чертежи, реестр исключений ОСВ, нерешённые вопросы
npm run docs:reviews:check     # Проверки обзоров: разметка ↔ карточка ↔ storage, граф алиасов, реестр ↔ каталог (exit 1)
npm run docs:reviews:aliases   # Только страница спорных алиасов и чертежей (alias-review.html)
npm run docs:reviews:drawings  # Только страница решений по спорным источникам чертежа (drawings-review.html)
npm run docs:reviews:lengths   # Только страница нерешённых вопросов: чертёж, длины и спорное место по артикулу
```

Порты dev: Postgres `5440`, backend `8012`, frontend `5172`.
Стенд E2E (`npm run test:e2e`) не делит их: Postgres `5441`, хранилище
`data/storage-e2e` (`.env.e2e`). Базу прогон тоже не делит ни с кем: `e2e:prep`
держит шаблон `<база>_template` (миграции + сиды, пересобирается при
расхождении с репозиторием) и клонирует его под прогон
(`<база>_run_<stamp>_<run-id>`), а после прогона клон сносится. Порты backend и
frontend стенд **не имеет** — [`frontend/scripts/run-e2e.mjs`](frontend/scripts/run-e2e.mjs)
берёт два свободных порта у ОС на каждый прогон, поэтому осиротевший стек
прошлого прогона не может сорвать следующий. Прогон против уже поднятого
стека — `PW_REUSE_STACK=1` вместе с `E2E_API_URL`/`PLAYWRIGHT_TEST_BASE_URL`
(тогда обёртка их не трогает).

### Свои node_modules и codegraph-индекс в worktree

`node_modules` в worktree — свой, не junction на основное дерево: общий каталог
переписывается установкой из соседнего worktree, а гейт на время установки теряет
`.bin/tsc` и краснеет на зелёном коде (#530). `node scripts/worktree-setup.mjs` —
он же `npm run setup` и setup-хук Orca из [`orca.yaml`](orca.yaml) — снимает
связь, ставит зависимости внутри worktree и строит локальный `.codegraph`.
Индекс в git не идёт, поэтому в новом worktree его нет и `--strict` краснеет по
делу (#359). До первого гейта — `npm run doctor`: он называет и общие
зависимости, и отсутствующий индекс.

В linked worktree перед коммитом/пушем задай `KTM_WORKTREE`, иначе `guard-tree`
даёт NO-GO (в основном дереве это явный no-op):
`$env:KTM_WORKTREE = (git rev-parse --show-toplevel).Trim()`.

Worktree с `node_modules`-junction (и pnpm) Vitest резолвит по реальному пути
вне корня работы. `realpathSync` для этого уже включён в
[`frontend/vitest.config.ts`](frontend/vitest.config.ts) — локальные шимы в PR
не добавлять: если frontend-тесты не стартуют, проверь конфиг, а не копируй
патч из другого worktree.

### Стенды: e2e агент запускает сам, devstack — в открытом терминале через Orca

**e2e агент запускает сам.** Стенд изолирован: клон своей базы-шаблона из
`.env.e2e` (у каждого репозитория своё имя), порты выдаёт ОС на каждый прогон,
стек поднимает и убирает сам Playwright. Числом одновременных прогонов на
машине управляет счётный семафор (`E2E_MAX_PARALLEL_RUNS`, по умолчанию 2;
слоты вне репозитория, поэтому видны всем worktree). Условия, при которых
прогон что-то доказывает (слот получен, чужого WIP в спеке нет, `CI` не задан,
`--retries=0`, в отчёте SHA/команда/workers/retries) — в
[`frontend/e2e/AGENTS.md`](frontend/e2e/AGENTS.md), разделы «Механика БД:
шаблон, клон, уборка» и «Кто запускает e2e».

**devstack агент перезапускает только в уже открытом соседнем терминале и
только через Orca.** Новых терминалов не создавать и стек из своей оболочки не
запускать. Перед финальным ответом (пользователь проверяет сразу после него):

1. `orca terminal list` — найти обычный shell-терминал этого worktree (не
   Qoder-терминал агента); состояние — `orca terminal read --terminal <handle> --screen`.
2. Проверить оба чека: backend `http://127.0.0.1:8012/api/health` и frontend
   через прокси `http://127.0.0.1:5172/api/health`.
3. Если в ответе менялись файлы backend/frontend или чек не зелёный —
   сначала прочитать экран терминала (`orca terminal read … --screen`).
   Терминал держит `npm run dev` на переднем плане: отправленный в него текст
   уходит в npm/Vite, а не в приглашение оболочки (Vite читает клавиши
   `r`/`q`). Дальше по состоянию:
   - в логе `WatchFiles detected changes … Reloading` и HMR, оба чека зелёные —
     стек уже подхватил правку, перезапуск не нужен;
   - dev не запущен, на экране приглашение (`PS>`/`$`) — отправить
     `npm run devrestart` и дождаться обоих health-чеков;
   - иначе — в живой процесс не печатать: попросить пользователя перезапустить
     стенд в его терминале.
4. Если открытого терминала нет — не поднимать стек самому: попросить
   пользователя открыть терминал в Orca одной строкой.
5. Отвечать только после зелёных чеков. Если код не менялся и стенд жив — не
   трогать.

Раздел не открылся или увёл на `/login` — dev использует **аварийный вход**
(Break Glass), а не OIDC: логин и пароль лежат в `.env.dev` (`BREAK_GLASS_USER` /
`BREAK_GLASS_PASSWORD`, шаблон — `.env.example`). Пароль в документацию не
переносится: `.env.dev` — источник правды, а значение в доке читалось бы как
дефолт.

e2e и backend-тесты агент запускает сам: `npm --prefix frontend run test:e2e:ui`
(клон своей БД, слот семафора) и изолированный pytest — чужих портов они не
занимают.

### Если dev-стек не поднимается или «падает сам»

| Симптом | Причина | Что делать |
|---------|---------|-----------|
| Страница по LAN-IP не открывается, `localhost` отвечает | Порт держит чужой процесс, слушающий только `127.0.0.1` | `npm run dev:ports` (кто держит) → `npm run dev:kill` |
| Vite: `Port 5172 is already in use` и уходит | Порт занят другим vite | `npm run dev:kill`, затем `npm run dev` |
| `alembic` / backend: `ConnectionRefusedError` при живом Postgres | В окружении осталась чужая `DATABASE_URL` (напр. на `:5432` вместо `:5440`) | Env-файл — источник правды: `.env.dev` перекрывает окружение сам. Если ошибка в чужом окружении — снять `DATABASE_URL` |
| Весь стек умер после правки `.py` | — | Не должен: `npm run backend` ведёт `backend/scripts/dev_server.py` (рестарт только рабочего процесса, скоуп `app/`, битый синтаксис не роняет API). Если упало — пришлите лог |

Детали реализации → [`backend/AGENTS.md`](backend/AGENTS.md) («Dev-режим») и [`docs/agent-registry.md`](docs/agent-registry.md) («Порты»).

## Синхронизация shared-файлов с HRMS

[`scripts/sync-manifest.json`](scripts/sync-manifest.json) — список файлов,
которые обязаны совпадать с соседним `../hrms`: модули
`frontend/src/modules/user-settings/` и `notifications/`, auth/OIDC, общий
backend-профиль и скрипты профилей. Сверка — `npm run verify:sync`
(`scripts/verify-sync.mjs`), она же в pre-push (lefthook) и в CI
(`.github/workflows/sync.yml`).

- **Правка файла из манифеста — правка в обоих репозиториях.** Перенеси копию
  в hrms тем же изменением и подними версию, иначе сверка не отличит перенос
  от «забыли»: режим `version` сверяет `USER_SETTINGS_MODULE_VERSION` /
  `NOTIFICATIONS_MODULE_VERSION` в `index.ts` модуля, у auth/OIDC-файлов —
  их константу `*_VERSION` (режим `content` вместе с `version`). Без бампа
  `verify:sync` краснеет на `hash mismatch`.
- Режимы: `content` — байт-эквивалент (CRLF/LF не различаются), `version` —
  только совпадение `*_VERSION`, `presence` — файл обязан существовать в обоих
  проектах, содержимое своё (хост-файлы модулей, напр. `ui.ts`).
- **Известный долг** живёт в [`scripts/sync-baseline.json`](scripts/sync-baseline.json):
  запись `{ path, kind, hash, reason, reviewed, expires }` подавляет ровно то
  расхождение, что было на момент снимка (`path + kind + hash`; `hash` — sha256
  локального файла, `none` — локального содержимого нет), и печатается как
  `known`. Правка файла на известном пути меняет hash и роняет прогон: снимок
  обновляют осознанно (`--update-baseline`), а не «оно и так в baseline».
  Долг закрыт — убери запись (висящая печатается как `stale`) и проверь
  `npm run verify:sync -- --strict`: `--strict` baseline игнорирует.
- Битый или неполный baseline — exit 2: это ошибка конфигурации, а не
  «всё совпало». `reviewed`/`expires` (пересмотр 2027-06-30) обязательны:
  запись без срока и содержимого — это выключение проверки, а не долг.
- `predev`/`prebuild` гоняют сверку только при `KTM_SYNCGATE=1` (лёгкий путь),
  pre-push — безусловно и с `--optional`: без соседнего `../hrms` шаг
  пропускается с сообщением (exit 0), иначе любой push из клона без соседа
  блокировался бы. Ручной `npm run verify:sync` строгий (без соседа exit 2).
  CI сверяет оба репозитория отдельным checkout.

## Тесты

Канон pytest → [`backend/tests/AGENTS.md`](backend/tests/AGENTS.md).

- Каждый прогон идёт через launcher `scripts/test-run.ps1`: он создаёт свою БД `ktm2000_test_<runid>` и в `finally` дропает только её. Параллельные прогоны не видят и не удаляют чужие БД.
- При нескольких параллельных агентах задавайте `PYTEST_NUM_WORKERS` (например `4`): иначе каждый `-n auto` захватит все ядра и машина перестанет отвечать. Слот heavy сериализует целые прогоны, но не воркеры внутри прогона.
- Тестовый Postgres поднят с `max_locks_per_transaction=256` (`infra/compose/docker-compose.test.yml`). Если прогон всё равно падает с `out of shared memory` — это соседние агенты: повторите с `PYTEST_NUM_WORKERS=2`, не отключая тесты.
- Отдельный тест — через launcher (изолированная БД): `npm run test:pytest -- -k shopflow`.
- Отладка без изоляции (serial, общая статичная БД, только отладка): `cd backend && python -m pytest tests/test_shopfloor_api.py::test_name -v`.
- `test:db:down` из тестовых launcher'ов не использовать.

## Локальный гейт — источник правды

GitHub Actions — фоновый второй взгляд. Готовность изменения определяет локальный
гейт: `pre-commit` по staged-файлам и умный `pre-push`
([`scripts/ci/pre-push-gate.mjs`](scripts/ci/pre-push-gate.mjs)). Branch protection
`main` больше не требует PR и required checks — только запрет force-push и удаления.

- `pre-commit`: ruff, eslint, typos, docs-links, guard-tree по staged-файлам.
- `commit-msg`: `commitlint` — Conventional Commits до появления коммита;
  merge-коммиты пропускаются.
- `pre-push`: `git diff origin/main...HEAD` → скоуп `docs` / `backend` / `frontend` /
  `full`; запускаются только герметичные шаги этого скоупа через
  `npm run gate -- --only=… --strict` (для `full` — `--strict --no-data`). Шаги
  `catalog-register` и `catalog-reviews` требуют живой прод-БД и storage: в
  pre-push они не входят, план печатает `data steps skipped`, а отсутствие или
  пустота стенда не требует обхода. Неизвестный путь, конфиги, обе зоны и
  отсутствие базы — полный `npm run gate`.
- **Data-шаги** — отдельный класс, не ярус: `gate:fast` и pre-push их не берут,
  полный `npm run gate` и `gate:e2e` включают, `npm run gate:data` оставляет
  только их. Без контейнера, при пустой или немигрированной базе шаг печатает
  `not-checked` с причиной, и только мигрированная БД с падающей проверкой
  красит гейт. Это не ослабление `--strict`: `missing` по-прежнему красный.
- **Мелкий фикс:** коммит в `main`, `git push` — pre-push прогоняет затронутый
  скоуп. Ветка и PR не нужны.
- **Глубокая работа:** локальная ветка или отдельный worktree; перед merge в
  `main` — полный `npm run gate -- --strict` (data-шаги уже внутри), затем merge
  и push. `npm run gate:data` — когда нужна только проверка каталога.
- **Агенту запрещены** `git commit --no-verify`, `git push --no-verify`,
  `LEFTHOOK=0` и любой обход хуков. Задача не готова, пока exit code гейта не `0`.
  Красный хук — задача, а не помеха; отключать правило или ослаблять порог нельзя.
  Человеку `--no-verify` — только аварийный выход с обязательной строкой в PR
  «почему `--no-verify`» и что проверили вместо гейта; для агента это нарушение.
- `e2e` в pre-push не входит: отдельный стенд и слот, запускается
  `npm run gate:e2e` перед релизом.
- Уборка веток: `git branch --merged main` не ловит патч-эквиваленты, перенесённые
  под другими SHA. Перед удалением «неслитой» ветки сверь
  `git cherry -v main <ветка>`: строки `-` означают, что патч уже в `main`.
  Проверь также, не висит ли за веткой открытый тикет, — и только потом удаляй.

Детали, замеры времени и таблица скоупов →
[`docs/quality/gates.md`](docs/quality/gates.md); хуки и политика пропуска →
[`docs/quality/hooks.md`](docs/quality/hooks.md).

## Dependabot: major-бампы

Major (или смена мажорной ветки базового образа/рантайма) — не автомерж.
Порядок:

1. Прочитать changelog/migration guide и выписать, что касается нашего кода.
2. Проверить, покрыто ли затронутое поведение тестами. Нет — сначала тикет на
   покрытие, бамп не мержим.
3. Зелёный CI, затем ручная проверка затронутого сценария на живом стенде.
4. Решение записать в комментарий PR: что проверили, чем рискуем, что дальше.

Закрыть major можно только с причиной и условием возврата, например:
«Несовместим: typescript-eslint требует `<6.1.0`. Вернуться, когда поддержка
TS 7 выйдет». Без такого комментария PR не закрываем; чтобы dependabot не
открывал его снова каждый цикл, добавляем `ignore` в `.github/dependabot.yml`.

Патчи и миноры — по зелёному CI. Исключение: обновления рантайма (например
python 3.15 в Dockerfile) — мержим при зелёном полном CI и без
deprecation-предупреждений в логе.

## Тяжёлые команды — через семафор `heavy`

`scripts/heavy.mjs` — машинный счётный семафор (контракт [mokevnin/heavy](https://github.com/mokevnin/heavy), реализация на Node: у heavy нет сборок под Windows, и `mise install` на windows-x64 падает). N слотов общие для всех worktree и агентов: команда, которой не досталось слота, ждёт, а не отбирает CPU у соседа.

- Тесты, типы, линтеры и сборки запускать **только через задачи**: `npm run gate`, `npm run test:pytest`, `npm run test:scripts`, `npm run --prefix frontend run typecheck|lint|test|build`. Они уже обёрнуты (включая шаг `ruff` гейта), отдельно `heavy` звать не нужно.
- Голая тяжёлая команда без задачи — только `node scripts/heavy.mjs -- <команда>` (так же в скриптах и хуках).
- Хук `pre-push` зовёт `scripts/ci/pre-push-gate.mjs`; тяжёлые шаги берут слот `heavy` по отдельности, поэтому на занятой машине push ждёт слот. `pre-commit` слот не берёт — там быстрые проверки по staged-файлам.
- Кто держит слоты: `node scripts/heavy.mjs --status`. Пул `default` — тесты, типы, линтеры, сборки; стенды Playwright считаются тем же ядром отдельно (`frontend/e2e/run-slots.mjs`, каталог `E2E_SEMAPHORE_DIR`, лимит `E2E_MAX_PARALLEL_RUNS`).
- Настройки: `HEAVY_SLOTS` (по умолчанию четверть ядер), `HEAVY_DIR`, `HEAVY_POOL` (по умолчанию `default`), `HEAVY_TIMEOUT` (секунды), `HEAVY_ON_TIMEOUT` (`fail`/`run`), `HEAVY_LOG` (JSON-строка на ожидание). Вложенный вызов того же пула видит `HEAVY_HELD` и очередь не берёт; занятый слот называет `HEAVY_SLOT`.
- В CI (`CI` задан и не равен `0`/`false`; пустая строка — тоже «локальная машина») очередь пропускается.

## Разведка

- Кросс-файловый вопрос («кто читает поле», «что тянет модуль») — один вызов
  CodeGraph `tools["codegraph"].codegraph_codegraph_explore` с именами 1–3
  символов или файлов: он возвращает исходник и путь вызовов. Широкий
  свободный вопрос отдаёт десятки символов обрезками и всё равно тянет Read.
  Grep/read — для точечной строки или когда инструмента нет в сессии.
- Внешние best practices — **Exa MCP** (`web_search_exa` / `web_search`).
- Файлы с кириллицей читать `read`/`grep`, а не через shell: `Select-String` и
  `Get-Content` печатают cp866-кракозябры. Без shell не обойтись —
  `mise run sh -- "<команда>"` (или `… | Out-File -Encoding utf8 tmp; Get-Content
  -Encoding utf8 tmp`). Остальное машинное окружение — toolchain и версии CLI,
  профиль PowerShell, обновление инструментов — `../harness/docs/INDEX.md`
  §«Операционные ветки» (mise → `stack/toolchain.md` §7; профиль и глобальный
  mise-конфиг генерируются harness).
- Сложная команда в shell (`python -c`, вложенные кавычки, `rg` с флагами, `$_`,
  here-string) — не изобретать на ходу: `../harness/docs/stack/shell-grammar.md`.
  Длинный вызов кладётся в `.ps1`/`.mjs` и запускается файлом.
- Ретро и разбор сессий: логи — `~/.local/share/opencode/opencode.db`, готовый
  дамп — `../harness/scripts/agents/session-dump.mjs`. Ответы на `question` лежат
  в `session_part.state.content`, финальные тексты — в `session_part` `type='text'`.
- Полная матрица MCP → [`docs/agent-registry.md`](docs/agent-registry.md).
- После значимых правок кода: `npx @colbymchenry/codegraph sync`. Индекс стареет незаметно — ответы по коду, изменённому после последнего `sync`, берутся из устаревшей выдачи, и это выглядит как правда. Сверить возраст: индекс лежит в `.codegraph/codegraph.db`, если он старше последнего коммита — `sync` ещё не делали.
- Индекс CodeGraph локальный и не в git (`.codegraph/` в `.gitignore`), поэтому на новой машине/клоне — один раз `npx @colbymchenry/codegraph init -y`, и только потом `sync`. `sync` не инициализирует: без индекса он падает с `CodeGraph not initialized`.
- MCP-сервер ставится отдельно и один раз на harness: `npx @colbymchenry/codegraph install -t <агент> -l global`. Пока он не установлен, `codegraph_explore` в сессии не будет — это состояние, а не правило; CLI (`npx @colbymchenry/codegraph query <символ>`) работает и без MCP, даёт тот же индекс.

## Чужие правки в рабочем дереве

Перед любым изменением файлов — `git status`. Правило обязательно для всех
агентов репо:

1. **Свои** правки — только файлы из спеки/тикета своей задачи, которые
   изменились после первого действия агента и объяснимы из истории его
   сессии. На старте работы агент фиксирует список файлов задачи и
   baseline `git status`.
2. **Чужие** правки (любое незакоммиченное вне этого списка) — никогда
   не ревертировать, не перезаписывать, не «чинить», не прятать в stash
   и не включать в свои коммиты.
3. Пересечение с чужой зоной обнаружено **до** правки → работу не начинать,
   вопрос пользователю и ожидание решения. Обнаружено **в процессе**
   (чужой агент изменил нужный файл) → замереть: не сохранять поверх,
   доложить и ждать. Молча «обходить» конфликт другой реализацией —
   запрещено.
4. Коммиты при живом WIP — только точечный `git add <свои файлы>`;
   `git add .` / `git add -A` запрещён, пока в дереве есть чужие изменения.
5. Исключение — прямая команда пользователя («убери в stash»,
   «закоммить всё»): она главнее настоящего правила.

## Стандарты кода

Правила, по которым ревьюер проверяет диф, — в
[`CODING_STANDARDS.md`](CODING_STANDARDS.md): FSD, `AsyncSession`, ledger,
изоляция тестов, коммиты и операторские тексты. Реализатору достаточно
разделов `backend/AGENTS.md` и `frontend/AGENTS.md`; полный список — у ревью.

## Документация (указатели)

| Файл | Содержание |
|------|------------|
| [`docs/context-index.md`](docs/context-index.md) | Карта всей документации |
| [`CODING_STANDARDS.md`](CODING_STANDARDS.md) | **Стандарты для ревью**: FSD, ledger, тесты, коммиты, операторские тексты |
| [`docs/project-overview.md`](docs/project-overview.md) | Архитектура, домен, UI-модули |
| [`docs/GETTING_STARTED.md`](docs/GETTING_STARTED.md) | Установка с нуля |
| [`docs/testing-guide.md`](docs/testing-guide.md) | Маршрутизатор тестирования |
| [`backend/tests/AGENTS.md`](backend/tests/AGENTS.md) | **Канон pytest** |
| [`backend/AGENTS.md`](backend/AGENTS.md) | Backend-конвенции |
| [`frontend/AGENTS.md`](frontend/AGENTS.md) | FSD, Vitest |
| [`frontend/e2e/AGENTS.md`](frontend/e2e/AGENTS.md) | **Канон E2E** (Playwright) |
| [`docs/agent-registry.md`](docs/agent-registry.md) | Порты, MCP-матрица |
| [`docs/quality/gates.md`](docs/quality/gates.md) | **Карта гейтов**: шаг → что ловит → чем доказан красный ход |
| [`docs/deployment.md`](docs/deployment.md#изменения-прод-данных-версии-допосле) | **Версии до/после** для правок прод-данных и каталога: `<label>`, `meta.json`, порядок, откат; чек-лист — [`docs/quality/changesets.md`](docs/quality/changesets.md) |
| [`docs/toolchain.md`](docs/toolchain.md) | Тулчейн: генерируется из `tools.json`, дрейф ловит `check:registry` |
| [`docs/ekranchik-catalog-sync.md`](docs/ekranchik-catalog-sync.md) | Синк каталога из прода: «Экранчик» и dev-БД + storage (`npm run verify:ekranchik` / `sync:ekranchik`) |
| [`docs/catalog/ktm-profile-register.md`](docs/catalog/ktm-profile-register.md) | **Реестр профилей**: строка на артикул, данные прод-БД, фото, связи, уверенность; `npm run docs:profiles` |
| [`docs/catalog/prod-changes.md`](docs/catalog/prod-changes.md) | **Журнал правок прод-данных**: метка, что, почему, бэкап «до/после», откат (артефакты — `data/storage-prod/backups/changesets/`) |

## Логи контейнеров

Каждый сервис в `infra/compose/docker-compose.prod.yml` обязан объявлять потолок лога:

```yaml
logging:
  driver: json-file
  options:
    max-size: "20m"
    max-file: "3"
```

Потолок — около 60 МБ на контейнер: без него json-лог растёт неограниченно. Новый сервис
в compose — сразу с этим блоком.

Прод ktm2000 крутится на рабочей машине, где хостового logrotate нет, — здесь блок
в compose единственная защита. На прод-сервере дополнительно стоит
`/etc/logrotate.d/docker-containers` (`size 200M`, `rotate 3`, `compress`, `copytruncate`).

`docker logs` отдаёт и ротированные файлы, поэтому его вывод больше текущего файла —
это не протечка потолка.

## Agent skills

### Issue tracker

Issues are tracked in GitHub Issues for `mavkasgit/ktm2000` via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary (needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout — one `GLOSSARY.md` + `docs/adr/` at root. See `docs/agents/domain.md`.
