<div align="center">

<img src="./frontend/public/favicon.svg" alt="KTM-2000 Logo" align="center" height="64" />

# KTM-2000

Локальная система производственного планирования и контроля для цехового производства.

[![TypeScript](https://img.shields.io/badge/TypeScript-blue?style=flat-square&logo=typescript&logoColor=white)](https://www.typescriptlang.org)
[![Python](https://img.shields.io/badge/Python-3.12+-blue?style=flat-square&logo=python&logoColor=white)](https://www.python.org)
[![FastAPI](https://img.shields.io/badge/FastAPI-v0.100+-green?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com)
[![React](https://img.shields.io/badge/React-18-blue?style=flat-square&logo=react&logoColor=white)](https://react.dev)

[Обзор](#обзор) • [Возможности](#возможности) • [Быстрый старт](#быстрый-старт) • [Команды](#команды-разработки) • [Документация](#документация)

</div>

---

## Обзор

KTM-2000 — локальная MES-система для цехового производства: планирование, учёт выполнения на участках, складской ledger и импорт данных из Excel. В dev-режиме PostgreSQL работает в Docker, а backend и frontend — на хосте с hot reload.

## Возможности

- **Справочники** — номенклатура, участки/ГХП, техкарты, маршруты
- **Планирование** — формирование планов, импорт из Excel
- **Контроль выполнения** — мониторинг статусов планов и задач
- **Участки (shopfloor)** — выдача в работу, брак, переделка
- **Складской учёт** — остатки, транзакции (`StockTransaction`), передачи между участками
- **Журнал действий** — аудит операций
- **Настройки** — бэкапы БД, пользователи и роли

## Быстрый старт

```bash
npm run setup

cd backend && python -m venv .venv
.venv\Scripts\Activate.ps1          # Windows PowerShell
pip install -r requirements.txt

cp .env.example .env.dev
npm run dev
```

- Frontend: `http://localhost:5172`
- API (Swagger): `http://localhost:8012/docs`

> [!NOTE]
> Пошаговая установка, seed и troubleshooting — [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md).

## Команды разработки

| Команда | Назначение |
|---------|------------|
| `npm run dev` | Postgres + миграции + backend + frontend |
| `npm run devkill` | Остановить dev-серверы (8012, 5172) |
| `npm run devrestart` | Перезапустить dev-окружение |
| `npm run db:makemigrate -- "описание"` | Создать миграцию |
| `npm run db:migrate` | Применить миграции |
| `npm run db:seed` | Демо-данные |
| `npm run test:pytest` | Тесты backend (рекомендуется; slow пропускаются) |
| `npm run prod:up` | Production в Docker |
| `npm run verify:sync` | Сверить shared-файлы с `../hrms` (строго: без соседа — ошибка) |

Сверка общих файлов с `../hrms` (`scripts/verify-sync.mjs`) запускается в
pre-push безусловно: расхождение shared-файла не должно уезжать в удалённый
репозиторий. Известный долг лежит в `scripts/sync-baseline.json` и подавляет
не путь целиком, а конкретное расхождение — `path` + `kind` + `hash` локального
файла на момент снимка. Правка файла на известном пути меняет `hash` и роняет
прогон: снимок обновляют осознанно, с датой пересмотра (`reviewed`, `expires:
2027-06-30`). Пересобрать снимок:

```bash
node scripts/verify-sync.mjs --other ../hrms --baseline scripts/sync-baseline.json --update-baseline
```

Ручной `npm run verify:sync` строгий: без соседнего `../hrms` — exit 2. Хук
pre-push вызывает ту же проверку с `--optional`: в клоне без соседа она
пропускается с сообщением, а не блокирует любой push. Переключатель
`KTM_SYNCGATE` остался только для `predev`/`prebuild`; решение и его поправка —
[ADR-0029](docs/adr/0029-vremennaya-priostanovka-syncgate-hrms-ktm.md).

Тестирование → [docs/testing-guide.md](docs/testing-guide.md). Production → [docs/deployment.md](docs/deployment.md).

## Документация

| Документ | Содержание |
|----------|------------|
| [docs/context-index.md](docs/context-index.md) | Индекс документации |
| [AGENTS.md](AGENTS.md) | Инструкции для AI-агентов |
| [docs/project-overview.md](docs/project-overview.md) | Архитектура и домен |
| [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md) | Установка с нуля |
| [docs/testing-guide.md](docs/testing-guide.md) | Тестирование |
| [docs/deployment.md](docs/deployment.md) | Production |
