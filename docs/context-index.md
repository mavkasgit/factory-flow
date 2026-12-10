# Context Index — KTM-2000

Карта документации проекта.

| Файл | Область | Когда использовать |
|------|---------|--------------------|
| [`README.md`](../README.md) | Точка входа (люди) | Обзор, быстрый старт, npm-команды |
| [`AGENTS.md`](../AGENTS.md) | Bootstrap (агенты) | Команды, CodeGraph, указатели |
| [`backend/AGENTS.md`](../backend/AGENTS.md) | Backend | FastAPI, stock ledger, миграции |
| [`backend/tests/AGENTS.md`](../backend/tests/AGENTS.md) | **Канон pytest** | Изоляция БД, правила, npm test-скрипты |
| [`frontend/AGENTS.md`](../frontend/AGENTS.md) | Frontend | FSD, Vitest |
| [`frontend/e2e/AGENTS.md`](../frontend/e2e/AGENTS.md) | **Канон E2E** | Playwright: env, фикстуры, спеки |
| [`e2e/`](e2e/) | **E2E: справочник** | Детали канона: механика БД стенда, ярусы и время, env/конфиг, pass-cache, реестр спек, отладка, регрессы |
| [`docs/frontend/`](frontend/README.md) | Frontend: обоснования | «Почему» к правилам `frontend/AGENTS.md`: таблицы, свежесть данных, окна, код-сплиттинг, количество, прототипы |
| [`project-overview.md`](project-overview.md) | Архитектура | Стек, домен, UI-модули, дерево каталогов |
| [`storage-vs-production-ui-experience.md`](storage-vs-production-ui-experience.md) | **Маршруты / UI** | «Цех / склад / транзит», `stage_kind`, контракт для фронтенда |
| [`auth-oidc.md`](auth-oidc.md) | **Auth / OIDC** | Authentik bridge, link order, dual-run, logout, env |
| [`GETTING_STARTED.md`](GETTING_STARTED.md) | Установка | Развёртывание с нуля, seed, troubleshooting |
| [`testing-guide.md`](testing-guide.md) | Тестирование | Маршрутизатор → AGENTS.md в backend/frontend |
| [`deployment.md`](deployment.md) | Деплой | Production, .env-файлы, бэкапы, хранение файлов и уборка сирот `imports/` (#288); **версии до/после** для правок прод-данных и каталога (#462) |
| [`agent-registry.md`](agent-registry.md) | ИИ-агенты | Порты и MCP-матрица скаутов |
| [`bulk-operations-core-v1.md`](bulk-operations-core-v1.md) | Пакетные операции | Bulk approve/delete |
| [`excel-import-10-unique-scenarios.md`](excel-import-10-unique-scenarios.md) | Импорт Excel | Сценарии и валидация |
| [`catalog-excel-format.md`](catalog-excel-format.md) | **Справочник сырья (Excel)** | Формат импорта/выгрузки, round-trip, нормы, «Фото» |
| [`catalog/ktm-profile-register.md`](catalog/ktm-profile-register.md) | **Реестр профилей KTM** | Одна строка на артикул: все данные прод-БД, фото, связи, уверенность, подтверждено/опровергнуто. Обновление: `npm run docs:profiles` |
| [`catalog/discrepancies-decisions.md`](catalog/discrepancies-decisions.md) | **Расхождения: очередь решений** | 13 открытых КПЗ-расхождений по группам + 10 N-расхождений (5 после #511) + 6 спорных источников чертежа (#578), одна рекомендация на пункт |
| [`excel-import-route-passport.md`](excel-import-route-passport.md) | Импорт плана | Парсинг маршрутов из Excel |
| [`plan-import-spec.md`](plan-import-spec.md) | **Импорт плана** | Спека ускорения/стабилизации импорта, коды строк, apply/rollback |
| [`stock-import-history-spec.md`](stock-import-history-spec.md) | **Импорт остатков** | Реестр батчей, просмотр, откат, удаление из списка (#232) |
| [`stock-import-1c-spec.md`](stock-import-1c-spec.md) | **Остатки из 1С (ОСВ)** | Разбор ОСВ, коды номенклатуры 1С, метры → штуки, мультилист (#455–#460) |
| [`adr/0077-import-ostatkov-iz-1c-kody-nomenklatury.md`](adr/0077-import-ostatkov-iz-1c-kody-nomenklatury.md) | **Остатки из 1С: решения** | Код 1С как атрибут артикула, метры как аудит, нормальная и сырьевая длины (#457) |
| [`adr/0078-tri-izobrazheniya-chertezh-v-prioritete.md`](adr/0078-tri-izobrazheniya-chertezh-v-prioritete.md) | **Фото и чертёж артикула** | Три изображения на артикул, чертёж в приоритете показа, разметка и сверка размеров (#463) |
| [`adr/0079-kanon-artikula-als-bez-defisa.md`](adr/0079-kanon-artikula-als-bez-defisa.md) | **Канон ALS без дефиса** | Слитная форма хранения, терпимое чтение дефисных написаний, миграция 083 отменена (#474) |
| [`adr/0080-shiriny-kolonok-predprosmotra-iz-dannykh.md`](adr/0080-shiriny-kolonok-predprosmotra-iz-dannykh.md) | **Ширины колонок из данных** | Адаптивное правило `H_full ≤ H_trunc × 1.05`, пилюли как ограничение, предсказанная высота строки, флаг (#475) |
| [`adr/0081-obzor-schitaet-tolko-otkrytye-plany.md`](adr/0081-obzor-schitaet-tolko-otkrytye-plany.md) | **Обзор: только открытые планы** | Снимок незакрытого объёма, закрытые планы исчезают, дата плана — не срок (#506–#508) |
| [`adr/0082-normalnaya-dlina-vniz-do-01m.md`](adr/0082-normalnaya-dlina-vniz-do-01m.md) | **Нормальная длина: вниз до 0,1 м** | Нормальная длина кратна 0,1 м, 1,35 — обрезаемая, сырьевые не округляются, слияние дублей реестра (#511) |
| [`adr/0090-materializaciya-podobrannogo-marshruta.md`](adr/0090-materializaciya-podobrannogo-marshruta.md) | **Подобранный маршрут материализуется в позицию** | Ячейка, справочник, фильтр и сортировка читают `route_resolved_*`, `route_id` остаётся входом резолва, список точек инвалидации (#548) |
| [`specs/plant-overview-dashboard.md`](specs/plant-overview-dashboard.md) | **Обзор: спека** | Итог по заводу, карточки участков, передачи в пути, сортировка, контракт ручки (#506–#508) |
| [`research/column-widths.md`](research/column-widths.md) | **Исследование ширин колонок** | Стенд, профили, H1–H4, `search`, пилюли, рантайм, что отклонено (#475) |
| [`equivalents-pool-spec.md`](equivalents-pool-spec.md) | **Эквивалентные артикулы** | Общий пул сырья: наличие, выдача, операторский слой (ADR-0073) |
| [`../GLOSSARY.md`](../GLOSSARY.md) | **Глоссарий домена** | Термины: батч импорта, строка импорта, импорт остатков, действие |
| [`quality/gates.md`](quality/gates.md) | **Карта гейтов** | Шаг → что ловит → где выполняется → чем доказан красный ход |
| [`quality/migrations.md`](quality/migrations.md) | **Контракт миграций** | Поля шапки, `migrations:check`, `db:makemigrate`/`db:migrate`, baseline истории |
| [`quality/criteria.md`](quality/criteria.md) | Приём инструментов | Восемь критериев; «новый инструмент не принимается потому, что он хороший» |
| [`quality/not-adopted.md`](quality/not-adopted.md) | Отказы и незакрытые дыры | Почему не приняли, что изменит ответ, чего у нас нет вообще |
| [`quality/hooks.md`](quality/hooks.md) | Хуки до коммита | lefthook: установка, скоупы, политика пропуска, запрет автоправок |
| [`quality/changesets.md`](quality/changesets.md) | **До/после правок прод-данных** | Чек-лист приёмки и шаблон `meta.json`: label, артефакты, откат (#462) |
| [`quality/adr-legacy.json`](quality/adr-legacy.json) | Датированное исключение ADR | Восемь решений до единого шаблона; новый файл туда не добавляется молча |
| [`quality/proven-checks.json`](quality/proven-checks.json) | Доказанные красные ходы | Шаг → дата → чем сломано; `prove-coverage` требует запись на каждый шаг |
| [`toolchain.md`](toolchain.md) | **Тулчейн (генерируемый)** | Инструменты из `tools.json`; расхождение ловит `npm run check:registry` |
| [`agents/domain.md`](agents/domain.md) | Доменные документы | Конвенция `GLOSSARY.md` + `docs/adr/` |
| [`adr/`](adr/) | ADR (решения) | Архитектурные решения: инварианты, откаты, миграции |
| [`research/`](research/) | Research | Исследования внешних систем (SAP, Odoo MRP/BOM) |
