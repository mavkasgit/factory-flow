# План реализации 2026-12-08 — решения грилла по открытым вопросам ночи

Решения приняты владельцем 2026-12-08 и записаны в домене:

- `docs/adr/0091-balans-raskroya-po-metram.md` — баланс раскроя по метрам.
- `docs/adr/0092-finalnyy-etap-poslednyaya-proizvodstvennaya-sekciya.md` — финальный
  этап = последняя производственная секция, «Отправка» без деления на ГП/П/ф.
- `GLOSSARY.md` — термины «Остаток раскроя», «Сбалансированный раскрой»,
  «Раскрой без этапа трансформации», «Финальный этап маршрута», переписанная «Отправка».

Задачи заведены в GitHub: **#553–#561** (метка `ready-for-agent`). Этот план — порядок
исполнения и команды проверки; исполняет владелец.

## 0. Preflight (один раз)

```powershell
git pull                     # main = 7e5ace43+
npm run doctor               # GO/NO-GO: ветка, env, node, .venv, индекс
npm run db:snapshot -- dump before-night-fixes   # dev-БД перед пересборкой демо
```

Глубокая работа — в отдельном worktree (`npm run setup` внутри), мелкие шаги можно в `main`.
Тяжёлое — только через npm-задачи, e2e — только через обёртки, `CI` пуст, `--retries=0`.

---

## 1. #553 — баланс раскроя по метрам (фундамент)

**Файлы:** `backend/app/services/plan_import_service.py`, `backend/app/services/excel_import.py`,
реестр предупреждений (`backend/app/seeds/canon/display_data.py`),
`backend/app/seeds/seeders/packing_plan_demo_seeder.py`, тесты импорта и сидера.

**Что сделать.**

1. Импорт считает `Σ вход_м` и `Σ выход_м` для каждой позиции (и одиночной, и группы).
2. `Σ выход > Σ вход` → ошибка строки (материал из воздуха).
3. `Σ выход < Σ вход` → предупреждение с точной разницей в метрах (код + подпись).
4. Выход другой длины при отсутствии трансформирующего этапа в маршруте → ошибка строки.
5. Демо-фикстуры: шесть П/ф-строк подготовки выровнять по длине (выход = вход,
   количество = вход), резку оставить на ГП/ламинации:
   АТ-6323 `1,8→1,35 ×260`, ЮП-2081 `1,35→0,9 ×220`, АТ-6324 `2,7→1,8 ×600`,
   ЮП-2972 `3,0→2,7 ×900`, ЮП-2972 `3,0→0,9 ×160→480`, ЮП-2972 `3,0→1,8 ×300`.
6. Тест сидера: баланс метров по всем блокам (PACKING, PREP, ANOD, PAIR, PENDING,
   UNPAIRED, LAMINATION) — регресс бенча B2.

**Проверка.**

```powershell
npm run test:pytest:full -- tests/test_excel_import.py tests/test_packing_plan_demo_seeder.py tests/test_lamination_plan_demo_seeder.py
npm run test:pytest:full -- tests/test_prep_stage_plan_import.py
npm run db:seed:packing-demo      # пересобрать демо на dev (reset)
```

**Готово, когда:** новые тесты красные до правки и зелёные после; демо-сид зелёный;
в предпросмотре импорта несбалансированная строка даёт предупреждение или ошибку по правилу.

---

## 2. #555 — не предсоздавать пост-трансформ задачи, убрать сирот

**Файлы:** `backend/app/services/plan_generation.py` (создание задач по стадиям),
`backend/app/transfers/services.py` (создание приёмника по факту), тесты передач и сидера.

**Что сделать.**

1. На релизе задачи создаются только для стадий до первого трансформирующего этапа
   включительно; пост-трансформ задачи — по первому приходу с фактическим габаритом.
2. Строки плана (`SectionPlanLine`) можно оставить на все этапы — задачи нет.
3. Уборка сирот: проще всего пересобрать демо без `--keep`
   (`npm run db:seed:packing-demo` — это прямой сброс оперативки, не миграция).
   Если прогресс демо нужно сохранить — снимок + прямой SQL по `work_tasks`
   со статусом `waiting_previous` и без прихода; на проде демо нет (владелец: «прод пустой»).
4. e2e-шаблон пересоберётся сам при изменении digest: `npm --prefix frontend run e2e:prep`.

**Проверка.**

```powershell
npm run test:pytest:full -- tests/test_transfer_dimensions.py tests/test_auto_transfer_batch_300.py tests/test_packing_plan_demo_seeder.py
npm run db:seed:packing-demo
npm run db:sql -- "select status, count(*) from work_tasks group by status"
npm --prefix frontend run e2e:prep
```

**Готово, когда:** после полного демо-прогона `stuck 0`, задач `waiting_previous` без
прихода — 0; упаковка появляется на доске после выхода материала с пилы; дневные планы
не ссылаются на удалённые задачи.

---

## 3. #556 — ручной путь «Готово к передаче» по габаритам

**Файлы:** `backend/app/transfers/transferable.py`, `backend/app/transfers/queries.py`,
`backend/app/services/shopfloor/send_budget.py`, тесты бюджетов.

**Что сделать.**

1. Чтение `NULL`-группы COMPLETE как `task.dimensions` — временный фолбэк, закрепить тестом.
2. Запретить писать COMPLETE без габарита в сидах и тестах (продуктовый путь уже пишет).
3. Бюджеты `task_transferable` и `task_transferable_lines_bulk`: строка на каждый
   фактический габарит, «произведено по габариту − передано по габариту».
4. Леджер не переписывать: `StockTransaction` append-only, исторические `NULL` читаются фолбэком.

**Проверка.**

```powershell
npm run test:pytest:full -- tests/test_transfer_budget_consistency.py tests/test_transferable_module.py tests/test_transfer_dimensions.py
npm --prefix frontend run test:e2e:smoke -- e2e/transfers-auto-accept.spec.ts --retries=0
```

**Готово, когда:** ручная передача пост-трансформ задачи показывает строки по 0,9/1,35 м,
сумма по габариту не превышает произведённое; e2e передачи зелёная.

---

## 4. #557 и #558 — усиление e2e

**#557.** `frontend/e2e/ui-helpers.ts` — `expectShippedViaUI` принимает ожидаемое
количество по каждой позиции; обновить pair-article-cycle, single-line-cycle,
sawing-four-lengths, prep-stock-source. Красный ход: остановить одну из четырёх позиций
S4 на середине маршрута — спека краснеет; откат — зелёная.

**#558.** `frontend/e2e/prep-stage-plan.spec.ts` — провести все варианты маршрута
(сверло+дробеструй, пресс-окно, пресс-гребёнка, чистый дробеструй), сверять состав
секций, остаток `PREP_STOCK` == плановое количество с нужной группой операций.

```powershell
$env:CI=''
npm --prefix frontend run test:e2e:ui -- e2e/pair-article-cycle.spec.ts --retries=0
npm --prefix frontend run test:e2e:ui:narrow -- e2e/sawing-four-lengths-cycle.spec.ts --retries=0
npm --prefix frontend run test:e2e:ui -- e2e/prep-stage-plan.spec.ts --retries=0
```

**Готово, когда:** обе спеки зелёные, красный ход #557 приложен к PR/тикету.

---

## 5. #554 — финальный этап и «Отправка»

**Файлы:** `backend/app/services/route_builder.py`, `backend/app/services/plan_import_service.py`
(перенос `is_final`), `backend/app/seeds/routes_seeder.py`, `backend/app/seeds/route_rule_profiles.py`
(новый профиль, кончающийся `FINISHED_STOCK`), `backend/app/seeds/seeders/packing_plan_demo_seeder.py`
(четвёртый маленький план на 2–3 позиции), тесты маршрута и e2e `final-release`.

**Что сделать.**

1. `is_final` — на последней производственной секции маршрута (у которой есть задача),
   независимо от склада/терминала после неё. Склад и терминал финальными не бывают.
2. `final_release`: адресат — следующий склад маршрута (любого типа), иначе склад ГП
   по умолчанию; терминал по-прежнему отклоняет выпуск.
3. Новый демо-профиль, кончающийся `FINISHED_STOCK`; четвёртый план демо показывает
   кнопку «Отправить».
4. Обновить тесты/e2e, которые ждут «Передать» на последнем производственном этапе.

**Проверка.**

```powershell
npm run test:pytest:full -- tests/test_route_builder.py tests/test_route_transit_stages_178.py tests/test_final_release_destination.py tests/test_packing_plan_demo_seeder.py
npm --prefix frontend run test:e2e:smoke -- e2e/final-release.spec.ts --retries=0
```

**Готово, когда:** полный демо-прогон даёт `FINAL_RELEASE > 0` на новом плане и `stuck 0`;
маршруты с терминалом довозят материал передачами без двойного движения.

---

## 6. #559–#561 — оставшееся e2e

- #559: анод-пара — печать «Спанбонд N · Стрейч M», обе стороны с остатком на ANODIZING.
- #560: непарный вариант пары (своя норма) и ламинация до SHIPPED с балансами по длинам.
- #561: переписать/удалить `dimensions-sawing`, зашить константы пилы в
  `sawing-multi-length-split`, добавить балансы по длинам в `sawing-four-lengths-cycle`.

Каждая — с красным ходом по канону `frontend/e2e/AGENTS.md` §«Регресс обязан уметь падать».

---

## 7. Финал

```powershell
npm run gate -- --strict
npm --prefix frontend run test:e2e:ui --retries=0      # или gate:e2e перед релизом
npm run db:seed:packing-demo                            # демо на новой модели
```

**Готово, когда:** полный гейт exit 0; демо-сид зелёный; открытые тикеты закрыты
или явно отложены с причиной.
