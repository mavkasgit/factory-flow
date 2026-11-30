# Спека: ГХП «Ламинация», иконка и «План ламинации»

Статус: реализовано; остаток решений закрыт 30.11.2026 (#491), демо-данные — раздел 11.
Изменения этого файла — только через новые тикеты.

## 1. Решения

| Вопрос | Решение |
|---|---|
| ГХП | Новая отдельная `LAMINATION`, `sort_order=40`, активна сразу |
| Иконка участка | `BetweenHorizontalStart` вместо `Layers` |
| Цвет | `#8B5CF6` без изменений |
| Маршрут | `RAW_STOCK → LAMINATION → DRILLING → SAWING → PACKING → FINISHED_STOCK → SHIPMENT → SHIPPED` |
| Сверло | После ламинации (в отличие от анодирования) |
| Шаблон | Новый `plan_lamination`, полная структура старой упаковочной карты A–T |
| Цвет | Колонка «Цвет»: код (`017`) или название (`Дуб`), гибкое сопоставление |
| Неизвестный/неоднозначный цвет | Строка `invalid`, не импортируется |
| Частичное совпадение | Операция назначается, предупреждение |
| Подвесы | Шаблон по умолчанию выключает округление, тумблер скрыт |
| Имя маршрута | `{output_kind} - {color} - {drill_op} - {saw_op} - {packing_op}` |
| Карточки ламинации (12 серий, 250 кодов 1С) | Отдельные тикеты #496 и #505, не входят в эту спеку |
| Порядок и резка | Ламинация до резки; длины режет `SAWING`; отдельная торцовка `LAM_TRIM` не заводится (решение 30.11.2026) |
| Плёнка | Отдельным артикулом сырья не ведём, расход и размер партии не считаем (решение 30.11.2026) |
| Чертежи карточек | Свои и алиасные — #463; PDF снимается в PNG |

Маршрут анодирования и профиль `packaging_map_rp` **не меняются**: ламинация —
отдельный профиль и отдельный шаблон. В будущем планы объединятся, но сейчас
раздельно.

## 2. Что не входит

- Карточки ламинации (12 серий: `60`, `70`, `72`, `80`, `110`, `120`, `314`,
  `318`, `664`, `2212`, `3326`, `3414`), флаг `is_laminated` и 250 кодов
  `product_1c_codes` — тикеты #496 и #505
  (`docs/specs/lamination-articles.md`).
- Маршруты и правила упаковочного/подготовительного профилей.
- Плёнка как отдельный артикул сырья, нормы расхода плёнки, размер партии —
  отложено 30.11.2026: не ведём, вернуться отдельным тикетом при необходимости.
- Изменения прод-данных и change-set — только в тикете карточек.

## 3. ГХП и иконка

### 3.1. `backend/app/seeds/spgs.py`

Добавить между `ANODIZING` (30) и `PACKING` (50):

```python
{
    "code": "LAMINATION",
    "name": "Ламинация",
    "description": "Ламинирование профилей: нанесение ПВХ-плёнки по цветам; участок ламинации",
    "storage_kind": "wip",
    "sort_order": 40,
    "icon": "BetweenHorizontalStart",
    "icon_color": "#8B5CF6",
    "section_codes": ["LAMINATION"],
},
```

ГХП активна: `seed_spgs` выставляет `is_active=True`. Складской секции у неё
нет — прецедент `PACKING` (только производственные участки).

### 3.2. Иконка участка

- `backend/app/seeds/sections.py`: у `LAMINATION` заменить `"icon": "Layers"` на
  `"icon": "BetweenHorizontalStart"`.
- `frontend/src/shared/ui/EntityDialog.tsx`: добавить
  `"BetweenHorizontalStart"` в `ICON_LIST`. `renderIcon` резолвит lucide
  автоматически; `EntityDialog.icons.test.ts` проверяет, что backend-имя есть в
  пикере.
- `backend/tests/test_lamination_section.py`: ожидать новую иконку.

## 4. Шаблон импорта `plan_lamination`

`backend/app/seeds/import_templates.py`: новая запись после
`upakovochnaya_karta_rp`.

```python
{
    "code": "plan_lamination",
    "name": "План ламинации",
    "is_active": True,
    "sort_order": 20,
    "column_mapping": {
        "sku": {"column": "A", "header": "Артикул"},
        "replenishment": {"column": "B", "header": "пополнение"},
        "product_name": {"column": "C", "header": "Наименование"},
        "raw_stock_ktm": {"column": "D", "header": "остатки сырья на КТМ"},
        "color": {"column": "E", "header": "Цвет"},
        "input_quantity": {"column": "F", "header": "кол-во шт. в 2,7"},
        "input_length": {"column": "G", "header": "Длина, м"},
        "operation": {"column": "H", "header": "Пробивка/сверловка"},
        "packaging": {"column": "I", "header": "Упаковка"},
        "note": {"column": "J", "header": "Примечание"},
        "output_length": {"column": "K", "header": "Длина после упак, м"},
        "output_quantity": {"column": "L", "header": "кол-во штук готовой продукции"},
        "west_quantity": {"column": "M", "header": "Запад"},
        "east_quantity": {"column": "N", "header": "Восток"},
        "output_kind": {"column": "O", "header": "Вид конечного продукта"},
        "comments": {"column": "P", "header": "Примечание", "aliases": ["Комментарии"]},
        "packaging_1_8_quantity": {"column": "S", "header": "Упаковка в 1,8"},
        "add_quantity": {"column": "T", "header": "Добавить", "aliases": ["добавить"]},
        "_config": {
            "default_normalize_hanger": False,
            "show_hanger_toggle": False,
        },
    },
}
```

`_config` — служебный ключ: `import_column_resolver.is_reserved_key` его
игнорирует, парсер колонок не ломается. `sort_order=20` — после упаковочной
карты (0) и подготовительного плана (10), чтобы e2e-хелпер
`apiGetActiveTemplate()` не начал брать чужой шаблон.

## 5. Профиль маршрута `lamination_plan`

`backend/app/seeds/route_rule_profiles.py`:

```python
{
    "code": "lamination_plan",
    "name": "План ламинации",
    "is_active": True,
    "priority": 800,
    "route_name_pattern": "{output_kind} - {color} - {drill_op} - {saw_op} - {packing_op}",
    "import_template_code": "plan_lamination",
    "route_sections": [
        "RAW_STOCK",
        "LAMINATION",
        "DRILLING",
        "SAWING",
        "PACKING",
        "FINISHED_STOCK",
        "SHIPMENT",
        "SHIPPED",
    ],
    "excel_column_passport": [...],
    "excel_passport_meta": {"source": "import_template", "synced_at": "..."},
}
```

Важно: `import_template_code` обязателен. У `prep_stage_plan` его нет — это
известный разрыв, из-за которого правила профиля не применяются при UI-импорте
(профиль ищется по `import_template_id`, `.limit(1)`). Для ламинации этот баг не
повторять.

Порядок `route_sections` — это и есть порядок этапов: сверло окажется после
ламинации. `ANODIZING`, `PRESSING`, `SHOT_BLAST`, `PREP_STOCK`, `WIP_STOCK` в
профиль не входят.

## 6. Правила выбора

`backend/app/seeds/selection_rules.py`, все с `profile_code: "lamination_plan"`.

### 6.1. `route_select`

| code | priority | условия | действия |
|---|---:|---|---|
| `lamination_core_sections` | 1000 | — | require `RAW_STOCK`, `LAMINATION`, `FINISHED_STOCK`, `SHIPMENT`, `SHIPPED` |
| `lamination_drill_route` | 900 | `payload.operation contains "сверл"` | require `DRILLING` |
| `lamination_no_drill_route` | 890 | `payload.operation not_contains "сверл"` | exclude `DRILLING` |
| `lamination_output_gp` | 700 | `payload.output_kind contains "ГП"` | require `SAWING`, `PACKING` |
| `lamination_output_pf` | 700 | `payload.output_kind contains "П/ф"` | exclude `SAWING`, `PACKING` |

`condition_logic: "or"` не использовать: движок его игнорирует. Пустой
`output_kind` не попадает ни в `ГП`, ни в `П/ф`; маршрут остаётся с
`SAWING`/`PACKING` (трактуем как ГП), импорт пишет предупреждение
`output_kind_not_set`.

### 6.2. `resolve_operations`

| code | priority | условия | действия |
|---|---:|---|---|
| `lamination_color_operation` | 100 | `payload.color not_empty` | `set_operation_by_mapping` `LAMINATION`/`LAMINATION`, `lookup_field=color`, 28 цветов |
| `lamination_drill_operation` | 100 | `payload.operation contains "сверл"` | set `DRILLING`/`DRILLING` → `DRILL` |
| `lamination_pack_glue` | 100 | `operation contains "клей"` | set `PACKING`/`PACKING` → `PACK_GLUE` |
| `lamination_pack_lens` | 100 | `operation contains "рассеивател"` и `not_contains "без"` | set `PACKING`/`PACKING` → `PACK_LENS` |
| `lamination_saw_length_0900` | 90 | как `saw_length_0900` | set `SAWING`/`SAWING` → `SAW_0900` |
| `lamination_saw_length_1350` | 90 | как `saw_length_1350` | `SAW_1350` |
| `lamination_saw_length_1800` | 90 | как `saw_length_1800` | `SAW_1800` |
| `lamination_saw_length_2700` | 90 | как `saw_length_2700` | `SAW_2700` |
| `lamination_saw_multi` | 90 | `outputs.1 not_empty` | `SAW_MULTI` |
| `lamination_saw_cut` | 95 | `input_length`/`output_length` не пусты, различаются, один выход | `SAW_CUT` |

Правила пилы дублируют `saw_*` упаковочного профиля: `profile_code` у них
`packaging_map_rp`, для нового профиля они не сработают. Дублирование — данные,
а не код; общий движок остаётся один. Без этих правил `SAWING` получит дефолт
группы `SAW` («Резка на пиле»), а не длину раскроя.

`PACKING` без правил получает дефолт группы `PACK` — это допустимо. Правила
`клей`/`рассеиватель` добавлены для полноты: если в колонке операции они есть,
операция уточняется.

### 6.3. Имя маршрута

`{color}` уже существует в `_NAME_VAR_MAPPING`, но жёстко указывает на
`("ANODIZING", "ANODIZING")`. Нужно сделать резолв по участку: если в маршруте
есть `ANODIZING` — брать его, иначе `LAMINATION`. Отдельной переменной `{decor}`
не вводить: это тот же цвет.

Имя маршрута: `"{output_kind} - {color} - {drill_op} - {saw_op} - {packing_op}"`,
например `ГП - Дуб - Сверловка - Резка на 0,9 м - Упаковка`.

## 7. Сопоставление цвета

Колонка «Цвет» нового шаблона — единственный источник операции ламинации.
Поддерживаются **код** (`017`) и **название** (`Дуб`), включая варианты
написания из ОСВ.

### 7.1. Таблица 28 цветов

| Код | Операция | Ключевые слова |
|---|---|---|
| 012 | `LAM_012` | `012`, `дуб вайт` |
| 013 | `LAM_013` | `013`, `белый` |
| 017 | `LAM_017` | `017`, `дуб` |
| 018 | `LAM_018` | `018`, `дуб натуральный` |
| 106 | `LAM_106` | `106`, `дуб сибириана` |
| 107 | `LAM_107` | `107`, `орех светлый` |
| 117 | `LAM_117` | `117`, `дуб деревенский`, `дуб деревен`, `дуб деревенск` |
| 301 | `LAM_301` | `301`, `клен северный`, `клён северный` |
| 307 | `LAM_307` | `307`, `дуб топаз` |
| 308 | `LAM_308` | `308`, `орех золотой` |
| 310 | `LAM_310` | `310`, `орех темный`, `орех тёмный` |
| 313 | `LAM_313` | `313`, `черное дерево`, `чёрное дерево` |
| 314 | `LAM_314` | `314`, `графит` |
| 408 | `LAM_408` | `408`, `ясень темный`, `ясень тёмный` |
| 409 | `LAM_409` | `409`, `ясень белый` |
| 410 | `LAM_410` | `410`, `дуб кантри` |
| 415 | `LAM_415` | `415`, `дуб светлый` |
| 417 | `LAM_417` | `417`, `дуб золотой` |
| 418 | `LAM_418` | `418`, `дуб античный` |
| 614 | `LAM_614` | `614`, `дуб грэй`, `дуб грей` |
| 615 | `LAM_615` | `615`, `дуб верден` |
| 616 | `LAM_616` | `616`, `дуб ваниль` |
| 617 | `LAM_617` | `617`, `дуб беленый`, `дуб белёный` |
| 618 | `LAM_618` | `618`, `дуб снежный` |
| 619 | `LAM_619` | `619`, `дуб каньон` |
| 620 | `LAM_620` | `620`, `дуб тобакко` |
| 621 | `LAM_621` | `621`, `вяз каньон` |
| 717 | `LAM_717` | `717`, `дуб глина` |

### 7.2. Семантика

Нормализация значения: `lower()`, `ё → е`, схлопывание пробелов, обрезка.

1. **exact** — значение целиком равно коду или названию. Операция назначается
   без предупреждения.
2. **partial** — значение содержит ровно один цвет, но с лишним текстом
   (`плёнка дуб`, `дуб 017`). Операция назначается, предупреждение
   `color_partial_match`.
3. **ambiguous** — значение содержит два разных цвета
   (`дуб натуральный 017`: код 017 и название 018). Строка `invalid`, ошибка
   `ambiguous_color`.
4. **unknown** — ни один код/название не найден. Строка `invalid`, ошибка
   `unknown_color`.
5. **empty** — колонка «Цвет» пуста. Строка `invalid`, ошибка `color_not_set`.

Правило «самый длинный матч побеждает»: `дуб натуральный` даёт `LAM_018`, а не
`LAM_017`; `ясень белый` — `LAM_409`, а не `LAM_013`. Код и название, указывающие
на разные операции, — это `ambiguous`, а не «код главнее».

### 7.3. Где реализовать

- Расширить действие `set_operation_by_mapping` режимом строгого матчинга
  (`match_mode: "strict"`) и диагностикой: `exact | partial | ambiguous |
  missing`, список совпавших кодов.
- Движок один: `backend/app/services/route_selection.py` (две копии — в
  `_resolve_operations` и `select_route_for_payload`; обе обязаны совпадать).
- `backend/app/services/plan_import_service.py` для профиля `lamination_plan`
  превращает диагностику в ошибки/предупреждения строки. Не дублировать 25
  маппингов в импорте.
- Коды ошибок/предупреждений добавить в `PLAN_IMPORT_ERROR_CODES` /
  `PLAN_IMPORT_WARNING_CODES` и в сторож `backend/tests/test_plan_import_codes.py`:
  - `color_not_set` (error)
  - `unknown_color` (error)
  - `ambiguous_color` (error)
  - `color_partial_match` (warning)
  - `output_kind_not_set` (warning)

## 8. Подвесы

- `_config` шаблона: `default_normalize_hanger: false`,
  `show_hanger_toggle: false`.
- `frontend/src/features/planning/lib/importTemplateConfig.ts` — чистый
  резолвер конфига из `column_mapping._config` с дефолтами
  `true`/`true` для остальных шаблонов.
- `frontend/src/features/planning/ImportWizard.tsx`:
  - при выборе шаблона выставлять `normalizeHangerQuantity` из конфига;
  - скрывать чекбокс «Округлять до кратности подвеса», если
    `showHangerToggle === false`;
  - ключ кэша превью уже включает флаг — не ломать.
- Сервер по-прежнему принимает `normalize_hanger_quantity`; шаблон лишь меняет
  дефолт в UI. Для API/e2e передавать `false` явно.

## 9. Тесты и приёмка

### Backend

- `test_lamination_section.py`: иконка `BetweenHorizontalStart`; `LAMINATION`
  есть в `lamination_plan.route_sections` и отсутствует в `packaging_map_rp` и
  `prep_stage_plan`. Старый тест `test_section_has_no_routes_yet` заменить.
- `test_lamination_spg_seed.py` (новый): `SPGS_DATA` содержит `LAMINATION` с
  `sort_order=40`, `section_codes=["LAMINATION"]`, `icon=BetweenHorizontalStart`;
  после `seed_spgs` ГХП активна и привязана только к `LAMINATION`.
- `test_lamination_plan_import.py` (новый): синтетический продукт `70` с длинами
  900/1350/1800/2700 и `is_laminated=True`; импорт строк:
  - `70` / `дуб` / 0,9 / операция «сверловка» / `ГП` → маршрут
    `RAW_STOCK → LAMINATION → DRILLING → SAWING → PACKING → FINISHED_STOCK →
    SHIPMENT → SHIPPED`; операции `LAM_017`, `DRILL`, `SAW_0900`; имя содержит
    «Дуб».
  - `70` / `018` / 1,35 / без операции / `П/ф` → без `DRILLING`, `SAWING`,
    `PACKING`; операция `LAM_018`.
  - `неизвестный` → `unknown_color`, `invalid`.
  - `дуб натуральный 017` → `ambiguous_color`, `invalid`.
  - `плёнка дуб` → `color_partial_match`, строка валидна.
  - пустой цвет → `color_not_set`, `invalid`.
  - пустой `output_kind` → `output_kind_not_set`, маршрут с `SAWING`/`PACKING`.
  - `normalize_hanger_quantity=false` → количество не округлено, нет
    `hanger_quantity_not_set`.
- `test_plan_import_codes.py`: новые коды в реестре.
- `test_seed_integrity.py`: профиль `lamination_plan` ссылается на
  существующий шаблон; `route_sections` существуют.
- `test_routes_seed.py`: динамический маршрут `dynamic_lamination_plan`
  создаётся, этапы в порядке профиля.

### Frontend

- `importTemplateConfig.test.ts`: дефолты и чтение `_config`.
- `EntityDialog.icons.test.ts`: `BetweenHorizontalStart` резолвится и есть в
  пикере.
- `ImportWizard` (Vitest, если есть стенд): шаблон ламинации скрывает тумблер и
  стартует с `normalizeHangerQuantity=false`.

### E2E

- `frontend/e2e/lamination-plan.spec.ts` — после тикета карточек 70/72:
  загрузка файла с шаблоном «План ламинации», строка `70`/«Дуб»/0,9, проверка
  маршрута и операции `LAM_017` в карточке строки/превью. Если карточек ещё нет —
  e2e-тикет заблокирован тикетом карточек.

## 10. Порядок реализации (граф тикетов)

1. ГХП `LAMINATION` + иконка + `ICON_LIST` + тесты участка.
2. Шаблон `plan_lamination` + профиль `lamination_plan` + `color` в имени
   маршрута. Заблокирован п.1 (общий `test_lamination_section.py`).
3. Правила `route_select`/`resolve_operations` (маршрут, сверло, пила, упаковка)
   и тесты импорта. Заблокирован п.2.
4. Строгий матчинг цвета и коды ошибок/предупреждений. Заблокирован п.3.
5. Подвесы в шаблоне (backend `_config` + frontend). Заблокирован п.2.
6. Карточки ламинации (12 серий, 250 кодов 1С) — #496 и #505, независимы.
7. Приёмочный e2e — после п.3–6.
8. Демо-данные: 20 строк по 12 карточкам, пред-сид сырья на `RAW_STOCK`,
   витрина готовой продукции, дневные планы участка — отдельная задача.

## 11. Демо-данные

`npm run db:seed:packing-demo` собирает третий план — «План ламинации»
(`LAMINATION_PLAN_ROWS`, 20 строк). До импорта сид кладёт на `RAW_STOCK`
партии сырья по `SKU + длина` (+20 % к входу) через импорт остатков, поэтому
маршрут расходует именно этот остаток. Строки распределены по
`LAMINATION → DRILLING → SAWING → PACKING`; на самой ламинации есть закрытые,
частично выполненные и ждущие выдачи задания. На `FINISHED_STOCK` — витрина
12 карточек × 0,9/2,7 м по 120 шт. Тесты:
`backend/tests/test_lamination_plan_demo_seeder.py`.

## 12. Ссылки

- `docs/specs/lamination-articles.md` — полный список 250 артикулов (12 серий).
- `docs/specs/lamination-70-72-articles.md` — исторический срез 70/72 (90 кодов).
- #491 — участок, операции, цвета.
- #496 — карточки 70/72 (история).
- #505 — 10 карточек, флаг `is_laminated`, операции `LAM_012/314/621`.
- `docs/plan-import-spec.md`, `docs/stock-import-1c-spec.md`, ADR-0010, ADR-0077.
