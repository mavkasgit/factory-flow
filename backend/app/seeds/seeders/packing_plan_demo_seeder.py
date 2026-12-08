from __future__ import annotations

"""Демо-данные «Участков» на основе реального упаковочного плана.

Фикстура ниже — срез реального ``Упаковочный план.xlsx`` (лист ``totalplan``):
55 реальных строк с артикулами, цветами, раскроем и упаковочными операциями.
Второй блок, ``PREP_PLAN_ROWS``, добавляет строки участков подготовки
(сверловка/пресс/дробеструй): у них свои операции, разные длины раскроя и
повторяющиеся артикулы — чтобы доска показала и обе операции пресса, и
несколько заданий одного артикула на участке. Третий блок, ``ANOD_PAIR_ROWS``,
даёт пары анодирования: один артикул двумя строками («П/ф» и «ГП»), которые
различаются только упаковочной операцией — на печатном листе участка они
сходятся в одну строку с разбивкой упаковки.

Четвёртый блок, ``PAIR_ARTICLE_ROWS``, закрывает правило парных артикулов
(#312): пара — не одна склеченная позиция ``A+B``, а две самостоятельные
позиции, у которых норма «количество на подвес» берётся у пары — если обе
строки пары пришли в плане (см. правило соседних строк в
``plan_import_service._pair_partner_row_is_adjacent``). Пятый,
``PENDING_PLAN_ROWS``, оставляет часть строк неутверждёнными и
утверждёнными-без-релиза: без них демо показывает только «всё в работе».
Шестой, ``UNPAIRED_PAIR_ROWS``, повторяет строки 10 и 11 реального «Плана
март 26 03» без пары: те же два артикула едут самостоятельными строками со
своими наименованиями и своей нормой подвеса на той же длине, что и пара.

Прогон идёт доменным путём, тем же, что и в UI: импорт плана → change set →
approve → release batch → ``work_tasks``, затем поверх — дневные планы.
Прямой записи в таблицы нет, поэтому инварианты (норма длин, маршрут,
``work_task`` только на производственных секциях) сохраняются теми же
проверками, что и в приложении.

Планов два, и это не украшение: у каждого свой шаблон импорта и свой профиль
маршрута. Первый — «Упаковочная карта РП» (``packaging_map_rp``, 16 колонок,
маршрут до отгрузки). Второй — «План подготовительного участка»
(#313, ``prep_stage_plan``, 7 колонок, маршрут ``RAW_STOCK`` → участки
подготовки → ``PREP_STOCK``): набор участков, колонок и правил другой, и
живой импорт «Плана подготовительного участка» без него не проверен.

Файл xlsx остаётся локальным (``.gitignore``), поэтому строки зафиксированы
здесь как код-данные — по образцу ADR-0004 для канона справочников.

Запуск: ``npm run db:seed:packing-demo`` (см. ``backend/scripts/seed_packing_demo.py``).
"""

from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from io import BytesIO

from openpyxl import Workbook
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.domain.dimensions import format_dimensions
from app.models.daily_plan import DailyPlan, DailyPlanItem
from app.models.import_template import ImportTemplate
from app.models.imports import ImportBatchMode, ImportFile
from app.models.internal_plan import SectionPlanLine
from app.models.product import (
    ProcessingFlag,
    Product,
    ProductLength,
    ProductPair,
    ProductProcessingFlag,
    ProductType,
    _length_key,
)
from app.models.production_plan import PlanPosition, PlanPositionStatus
from app.models.release_batch import ReleaseBatch, ReleaseBatchType
from app.models.route import RouteRuleProfile, RouteStage
from app.models.section import Section
from app.models.user import User
from app.models.work_task import (
    RESOLVED_WORK_TASK_STATUSES,
    WorkTask,
    WorkTaskStatus,
)
from app.seeds.canon.registry import build_plant_config
from app.seeds.seeders.cleanup_seeder import clear_generated_production_data
from app.services.action_journal_service import action_journal_service
from app.services.material_operations import completed_operations_through_stage
from app.services.plan_generation import create_release_batch, release_batch
from app.services.plan_import_service import create_excel_import_change_set
from app.services.plan_position_hanger import position_dimensions_for_task
from app.services.production_plan_service import apply_change_set, approve_plan_position
from app.services.route_storage_classifier import SECTION_TYPE_PRODUCTION, STOCK_TYPES
from app.services.shopfloor_service import complete_task
from app.stock import QualityState, Reason, StockCommand, StockCommandService
from app.stock.import_service import RemainderItem, apply_remainders_import
from app.stock.models import StockBalance
from app.stock.services import (
    StockProjectionManager,
    completed_operations_match_clause,
    dimensions_match_clause,
)
from app.transfers.services import transfer_send

PACKING_SECTION_CODE = "PACKING"
DEMO_PLAN_MARKER = "DEMO"

# Префиксы имён файлов и release-batch демо (T-11): единственное место, где
# они строятся. Имена файлов собирает ``_demo_filename``, имена батчей —
# ``_demo_batch_name``; guard «уже загружено» (``_existing_demo_seed_marker``)
# сверяется с этими же константами, поэтому переименование шаблона имени
# больше не может молча отключить guard: маркер один, билдеры одни.
_DEMO_FILE_PREFIX = f"demo-{DEMO_PLAN_MARKER.lower()}-"
_DEMO_BATCH_PREFIX = f"{DEMO_PLAN_MARKER}: {_DEMO_FILE_PREFIX}"


def _demo_filename(plan_name: str, day: str) -> str:
    """Имя xlsx-файла демо-плана: префикс демо + план + день снятия."""
    return f"{_DEMO_FILE_PREFIX}{plan_name}-{day}.xlsx"


def _demo_batch_name(filename: str) -> str:
    """Имя release-batch по имени файла демо-плана (тот же префикс, T-11)."""
    return f"{DEMO_PLAN_MARKER}: {filename.rsplit('.', 1)[0]}"

# Склад готовой продукции: на него сид кладёт витрину готовой продукции
# ламинации. Остатки под незакрытые позиции сюда не ложатся (T-10): выдача
# первой стадии ищет предшествующий склад маршрута, а не конечный транзит.
FINISHED_STOCK_SECTION_CODE = "FINISHED_STOCK"

# Все производственные участки доски, которые демо обязано оживить. Шесть из
# шести: пилу/упаковку/анодирование наполняют базовые строки «Упаковочного
# плана» (``PACKING_PLAN_ROWS``), сверловку/пресс/дробеструй — блок строк
# подготовки (``PREP_PLAN_ROWS``).
DEMO_SECTION_CODES = ("DRILLING", "PRESSING", "SHOT_BLAST", "SAWING", "PACKING", "ANODIZING")

# Участок ламинации живёт отдельным планом; он не входит в «шестёрку»
# упаковочного демо, но сидер обязан загрузить его секцию и посчитать задания.
DEMO_LAMINATION_SECTION_CODE = "LAMINATION"

# Участки, между которыми по кругу делятся базовые 55 строк фикстуры. Порядок —
# часть контракта доски: ``_target_section_for`` отсчитывает круг от порядкового
# номера позиции, поэтому его нельзя менять, не переиграв прогресс всех базовых
# позиций (историю 55 заданий тест защищает отдельно).
DEMO_RUN_SECTION_CODES = ("SAWING", "PACKING", "ANODIZING")

# Участки подготовки, между которыми делятся новые строки ``PREP_PLAN_ROWS``.
# Строки блока идут тройками «сверловка → пресс → дробеструй», и при том же
# круговом разборе каждая тройка останавливается на своём участке: сверловка не
# заходит на пресс и наоборот (правила ``drill``/``press_section``), дробеструй
# же есть в маршруте у всех.
DEMO_PREP_SECTION_CODES = ("DRILLING", "PRESSING", "SHOT_BLAST")

# Участок прогона пар анодирования. У пары обе строки (спанбонд и стрейч) должны
# остановиться именно на анодировании: тогда они есть и на доске участка, и в
# его дневном плане, а печатный лист сводит их в одну строку с разбивкой
# упаковки. Круг здесь из одного участка — иначе половина пар уехала бы на пилу.
DEMO_ANOD_SECTION_CODES = ("ANODIZING",)

# Профиль маршрута, по которому демо-позиции собирают этапы. Шаблон листа
# демо — «Упаковочная карта РП», и разбирать его операции должен тот же профиль,
# что и живой импорт: иначе позиции уедут на шаблонный маршрут с заглушками.
DEMO_ROUTE_PROFILE_CODE = "packaging_map_rp"

# Профиль маршрута второго набора плана — «План подготовительного участка»
# (#313). Маршрут заканчивается складом подготовки, поэтому задания сид даёт
# только трём участкам подготовки, а не всему маршруту.
DEMO_PREP_STAGE_PROFILE_CODE = "prep_stage_plan"

# Код шаблона импорта второго плана. У профиля ``prep_stage_plan`` нет связи
# ``import_template_id`` (в сиде профиля нет ``import_template_code``), поэтому
# и шаблон, и профиль демо передаёт в импорт явно.
DEMO_PREP_STAGE_TEMPLATE_CODE = "plan_prep_stage"

# Третий план демо — «План ламинации» (#491/#505). Профиль и шаблон живут в
# сидах справочников; демо берёт их из БД, как и подготовительный план.
DEMO_LAMINATION_PROFILE_CODE = "lamination_plan"
DEMO_LAMINATION_TEMPLATE_CODE = "plan_lamination"

# Четвёртый, маленький план — выпуск на склад ГП (ADR-0092). Маршрут
# кончается FINISHED_STOCK, поэтому на последней производственной стадии
# (PACKING) видна кнопка «Отправить», а материал не уезжает на терминал.
DEMO_FINISHED_STOCK_PROFILE_CODE = "finished_stock_release"
DEMO_FINISHED_STOCK_TEMPLATE_CODE = "plan_finished_stock"

# Склад сырья: сюда демо кладёт предварительный остаток, из которого маршрут
# ламинации реально забирает материал. Это не декоративная витрина: выдача
# первого этапа ищет баланс по этому же ключу (SKU + длина + пустые операции).
RAW_STOCK_SECTION_CODE = "RAW_STOCK"

# Состояния, в которых сид оставляет позиции плана. ``released`` — обычный
# хвост прогона; два остальных нужны, чтобы доска планирования показывала и
# работу, до которой ещё не дошли: неутверждённые строки и утверждённые без
# релиза. Значение живёт в строке фикстуры (ключ ``lifecycle``) и в лист не
# попадает — это распределение сидера, а не данные шаблона импорта.
LIFECYCLE_DRAFT = "draft"
LIFECYCLE_APPROVED = "approved"
LIFECYCLE_RELEASED = "released"
LIFECYCLES = (LIFECYCLE_DRAFT, LIFECYCLE_APPROVED, LIFECYCLE_RELEASED)

# Окружения, в которых сид, сносящий оперативку, запускать нельзя (канон
# ``routes_seed``: force-защита по ``settings.ENV``).
PROD_ENVS = {"prod", "production"}

# Приватные функции выдачи и поиска склада: в них уже весь разбор «первый этап —
# со склада, остальные — с предыдущей задачи»; дублировать эту логику в сидере
# значило бы завести второе место, где меняются правила выдачи.
from app.api.routes.production_planning import (
    _ensure_task_issued_via_transfer,
    _find_preceding_stock_line,
)

# Раскладка демо-прогресса по позициям плана: первые выполнены полностью,
# следующие — в работе, хвост — выданы и ждут оператора. Доли, а не числа:
# фикстура может меняться, а картина «старые планы закрыты, свежие в работе»
# должна сохраняться.
_PROGRESS_BUCKETS = (("done", 0.15), ("partial", 0.35), ("issued", 0.5))

# Сколько дневных планов приходится на каждый день истории (от самого старого).
# Сумма — число карточек в панели; даты с несколькими планами дают в UI
# номера №1/№2, как в реальном цехе.
_PLANS_PER_DAY = (2, 2, 1, 2, 1, 1, 1, 1, 1)

# Колонки «Упаковочной карты РП» в порядке шаблона ``upakovochnaya_karta_rp``.
_PLAN_HEADERS = [
    "Артикул",
    "пополнение",
    "Наименование",
    "остатки сырья на КТМ",
    "Цвет",
    "кол-во шт. в 2,7",
    "Длина, м",
    "Пробивка/сверловка",
    "Упаковка",
    "Примечание ",
    "Длина после упак, м",
    "кол-во штук готовой продукции",
    "Запад",
    "Восток",
    "Вид конечного продукта",
    "Комментарии",
]

# 38 строк реального упаковочного плана: ЮП/АТ-артикулы, цвета, раскрой
# (2,7 → 2,4 / 1,35 / 0,9) и две упаковочные операции (поф, смотка спанбондом).
PACKING_PLAN_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ЮП-2616",
        "name": "Кант универсальный 47мм 2,7 анод черный мат",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 300,
        "output_length_m": 2.7,
        "output_quantity": 300,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3270",
        "name": "Микроплинтус 16-20мм 2,4м анод. черный матовый",
        "color": "черный",
        "input_length_m": 2.4,
        "input_quantity": 2000,
        "output_length_m": 2.4,
        "output_quantity": 2000,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-3233",
        "name": "Микроплинтус 18мм 2,4м анод. черный матовый",
        "color": "черный",
        "input_length_m": 2.4,
        "input_quantity": 3000,
        "output_length_m": 2.4,
        "output_quantity": 3000,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "АТ-4863",
        "name": "РП-АКП-01 2,7 м анод.шампань, матов",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 2.7,
        "output_quantity": 150,
        "operation": "окно",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-460",
        "name": "РП-АКП-03 2,7 м анод.медь матов",
        "color": "медь",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 2.7,
        "output_quantity": 150,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "АТ-7314",
        "name": "РП-АКП-03-12,5 2,7 м анод.шампань, матов",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 300,
        "output_length_m": 2.7,
        "output_quantity": 300,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "АТ-4892",
        "name": "РП-АКП-09 2,7 м анод.серебро, матов",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 500,
        "output_length_m": 2.7,
        "output_quantity": 500,
        "operation": "окно",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3485",
        "name": "РП-АКП-11 2,7 м анод.золото Матов",
        "color": "золото",
        "input_length_m": 2.7,
        "input_quantity": 270,
        "output_length_m": 2.7,
        "output_quantity": 270,
        "operation": "окно",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6844",
        "name": "РП-АКП-13 2,7 м анод.серебро. матов",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2900",
        "name": "РП-АКП-16-10 2,7 м анод серебро матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 500,
        "output_length_m": 2.7,
        "output_quantity": 500,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-137",
        "name": "РП-АКП-20-12 2,7 м анод черный матовый",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 300,
        "output_length_m": 2.7,
        "output_quantity": 300,
        "operation": "гребенка",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3168",
        "name": "Стык 33 мм на клеевой основе 2,7 анод.титан матовый",
        "color": "титан",
        "input_length_m": 2.7,
        "input_quantity": 50,
        "output_length_m": 0.9,
        "output_quantity": 150,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2083",
        "name": "Стык 38 мм. 2,7   анод.серебро, матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 200,
        "output_length_m": 2.7,
        "output_quantity": 200,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "АТ-7121",
        "name": "Стык с дюбелем 30 мм 2,7   анод. серебро матовы",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 0.9,
        "output_quantity": 450,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2630",
        "name": "Стык с дюбелем 40мм 2,7 анод.серебро матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-081",
        "name": "Стык Т-образный (гибкий) 13мм 2,7 м   анод.серебро.мат",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 1000,
        "output_length_m": 2.7,
        "output_quantity": 1000,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3177",
        "name": "Стык Т-образный (укороченная ножка) 14мм  2,7 анод черный  мат",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 200,
        "output_length_m": 2.7,
        "output_quantity": 200,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-3123",
        "name": "Стык Т-образный (укороченная ножка) 18мм 2,7 анод серебро мат",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 500,
        "output_length_m": 2.7,
        "output_quantity": 500,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2902",
        "name": "Стык Т-образный 20мм 2,7 анод серебро мат",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 1000,
        "output_length_m": 2.7,
        "output_quantity": 1000,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3473",
        "name": "Стык Т-образный 26мм 2,7 анод.серебро, матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 500,
        "output_length_m": 2.7,
        "output_quantity": 500,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-3242",
        "name": "Угол 20*20 внешний на клеевой основе  2,7 анод.серебро матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 2.7,
        "output_quantity": 150,
        "operation": "клей",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2627",
        "name": "Угол 21*21  2,7   анод. серебро мат",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 200,
        "output_length_m": 0.9,
        "output_quantity": 600,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-048",
        "name": "Угол 24*18  2,7   анод.золото, матовый",
        "color": "золото",
        "input_length_m": 2.7,
        "input_quantity": 50,
        "output_length_m": 1.35,
        "output_quantity": 100,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-1401",
        "name": "Уголок 10*10 3,0 анод.черный, матовый",
        "color": "шампань",
        "input_length_m": 3.0,
        "input_quantity": 100,
        "output_length_m": 3.0,
        "output_quantity": 100,
        "operation": "",
        "packing": "гп, этикетка с шк и наименованием на каждый профиль, смотка спанбонд п",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-011",
        "name": "Уголок 20*20 3,0 анод.серебро матовый",
        "color": "серебро",
        "input_length_m": 3.0,
        "input_quantity": 500,
        "output_length_m": 3.0,
        "output_quantity": 500,
        "operation": "",
        "packing": "гп, этикетка с шк и наименованием на каждый профиль, смотка спанбонд п",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2004",
        "name": "Уголок 25*25 3,0 анод.черный матовый",
        "color": "черный",
        "input_length_m": 3.0,
        "input_quantity": 700,
        "output_length_m": 3.0,
        "output_quantity": 700,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-1629",
        "name": "Уголок 30*30 3,0 анод.серебро матовый",
        "color": "серебро",
        "input_length_m": 3.0,
        "input_quantity": 440,
        "output_length_m": 3.0,
        "output_quantity": 440,
        "operation": "",
        "packing": "гп, этикетка с шк и наименованием на каждый профиль, смотка спанбонд п",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2012",
        "name": "Угол 40*20 2,7 анод. серебро мат. с резин встав (черная)",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 50,
        "output_length_m": 0.9,
        "output_quantity": 150,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2878",
        "name": "Угол со скрытым креплением 40*22 2,7 анод.черный матовый",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 0.9,
        "output_quantity": 450,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2695",
        "name": "Накладка угла со скрытым креплением 40х22 ЮП-2695 2,75 под анод",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 0.9,
        "output_quantity": 450,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-1767",
        "name": "Широкий стык 100мм 2,7 анодир. серебро матовое",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 70,
        "output_length_m": 0.9,
        "output_quantity": 210,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2628",
        "name": "Широкий стык 60мм  2,7   анодир. серебро матовое",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 200,
        "output_length_m": 0.9,
        "output_quantity": 600,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-003",
        "name": "Полоса 20мм 2,7 анод.черный матовый",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 200,
        "output_length_m": 2.7,
        "output_quantity": 200,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2464-1",
        "name": "Плинтус потайной 50х15 мм 2,5м анод. черный матовое",
        "color": "черный",
        "input_length_m": 2.5,
        "input_quantity": 700,
        "output_length_m": 2.5,
        "output_quantity": 700,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-1875",
        "name": "Плинтус алюминиевый 60 мм 2,5м анод.черный. мат",
        "color": "черный",
        "input_length_m": 2.5,
        "input_quantity": 2160,
        "output_length_m": 2.5,
        "output_quantity": 2160,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-1880",
        "name": "Плинтус алюминиевый 80 мм 2,5м анод.черный. Мат",
        "color": "черный",
        "input_length_m": 2.5,
        "input_quantity": 1970,
        "output_length_m": 2.5,
        "output_quantity": 1970,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ALS1360",
        "name": "Плинтус алюм под светодиодную ленту JD 22-60мм led 2,5м анод черный матовый в компл рассеив 1шт.",
        "color": "черный",
        "input_length_m": 2.5,
        "input_quantity": 120,
        "output_length_m": 2.5,
        "output_quantity": 120,
        "operation": "рассеиватель",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-3688",
        "name": "Плинтус алюм потайной SSZ-50мм 2,5м анодированный черный матовый",
        "color": "черный",
        "input_length_m": 2.5,
        "input_quantity": 560,
        "output_length_m": 2.5,
        "output_quantity": 560,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-3361",
        "name": "Плинтус алюминиевый SSZ-80мм 2,5м анод серебро мат в компл с крепежом 5шт",
        "color": "серебро",
        "input_length_m": 2.5,
        "input_quantity": 300,
        "output_length_m": 2.5,
        "output_quantity": 300,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-3690",
        "name": "Плинтус алюминиевый SSZ-60мм 2,5м анод серебро мат в компл с крепежом 5шт",
        "color": "серебро",
        "input_length_m": 2.5,
        "input_quantity": 700,
        "output_length_m": 2.5,
        "output_quantity": 700,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2183",
        "name": "РП-АКП-08 2,7 м анод серебро матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "АТ-4893",
        "name": "РП-АКП-11 2,7 м анод.золото. Матов",
        "color": "золото",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 2.7,
        "output_quantity": 150,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "АТ-7262",
        "name": "РП-АКП- ECO 2,7 м анод.серебро, матов",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 500,
        "output_length_m": 2.7,
        "output_quantity": 500,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "АТ-4888",
        "name": "РП-АКП-21 (гибкий) 2,5 м анод.серебро, матов",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 2.7,
        "output_quantity": 150,
        "operation": "гребенка",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-3167",
        "name": "Стык 36 мм на клеевой основе 0,9   анод.золото матовый",
        "color": "золото",
        "input_length_m": 2.7,
        "input_quantity": 50,
        "output_length_m": 0.9,
        "output_quantity": 150,
        "operation": "клей",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2910",
        "name": "Стык Т-образный 23мм разносторонний 2,7 анод серебро матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 300,
        "output_length_m": 2.7,
        "output_quantity": 300,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/Ф",
    },
    {
        "sku": "ЮП-009",
        "name": "Уголок 15*15 3,0 анод.серебро матовый",
        "color": "серебро",
        "input_length_m": 3.0,
        "input_quantity": 500,
        "output_length_m": 3.0,
        "output_quantity": 500,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/Ф",
    },
    {
        "sku": "ЮП-3019",
        "name": "Угол 24*10 2,7 анод. серебро матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 0.9,
        "output_quantity": 450,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2082",
        "name": "Угол 25*25 0,9   анодированный серебро, матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 50,
        "output_length_m": 0.9,
        "output_quantity": 150,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2397",
        "name": "Швеллер 10*10*10 3,0 анод.черный матовый",
        "color": "черный",
        "input_length_m": 3.0,
        "input_quantity": 100,
        "output_length_m": 3.0,
        "output_quantity": 100,
        "operation": "",
        "packing": "гп, этикетка с шк и наименованием на каждый профиль, смотка спанбонд п",
        "kind": "ГП",
    },
    {
        "sku": "ALS798",
        "name": "Плинтус алюминиевый 17 мм 2,5м анод.серебро матовый",
        "color": "серебро",
        "input_length_m": 2.5,
        "input_quantity": 300,
        "output_length_m": 2.5,
        "output_quantity": 300,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ALS1103",
        "name": "Плинтус алюминиевый 40 мм 2,5м анод. серебро матовый",
        "color": "серебро",
        "input_length_m": 2.5,
        "input_quantity": 500,
        "output_length_m": 2.5,
        "output_quantity": 500,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/Ф",
    },
    {
        "sku": "ALS1320",
        "name": "Плинтус алюм под светодиодную ленту JD 21-60мм led 2,5м анод черный матовый",
        "color": "черный",
        "input_length_m": 2.5,
        "input_quantity": 500,
        "output_length_m": 2.5,
        "output_quantity": 500,
        "operation": "Без рассеивателя",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/Ф",
    },
    {
        "sku": "ЮП-2975",
        "name": "Плинтус алюм под светодиодную ленту JD 22-80мм led 2,5м анод серебро матовый в компл рассеив 1шт",
        "color": "серебро",
        "input_length_m": 2.5,
        "input_quantity": 300,
        "output_length_m": 2.5,
        "output_quantity": 300,
        "operation": "Без рассеивателя",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/Ф",
    },
    {
        "sku": "ALS917",
        "name": "Алюминиевая декоративная вставка 5,3*6 ZU2.0-5.5 T1.8L 2,7м анодированный черный матовый",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 2.7,
        "output_quantity": 150,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
)


# Строки участков подготовки. Блок собран тремя под-кортежами (по одной
# первичной операции на участок) и перемешан тройками ниже: разбор по кругу
# (``_target_section_for``) останавливает каждую тройку на её участке, поэтому
# 10 строк сверловки действительно становятся 10 заданиями сверловки, а не
# «уезжают» на соседний участок. Артикулы внутри блока повторяются (несколько
# строк на один артикул) — так на доске видно несколько заданий одного
# артикула; строки различаются количеством и/или раскроем, иначе импорт счёл бы
# их дублями.
#
# Артикулы — реальные каталожные, и длина строки взята как **нормальная
# (готовая) длина этого товара** из каталога: ``product_lengths.raw_length_mm IS
# NULL``. Заготовка (строка, где ``raw_length_mm`` заполнен и равен длине:
# 2750/1830/3050/2550/2760) длиной изделия не является и в фикстуру не идёт —
# иначе в плане стояло бы «2,75» вместо дела. Каталог даёт всего 10 подходящих
# артикулов вне базовых 55, поэтому блоки подготовки делят семь из них, а три
# остаются парам анодирования.
#
# «Пробивка/сверловка»: «сверло» → DRILLING (DRILL), «окно»/«гребенка» →
# PRESSING (PRESS_WINDOW/PRESS_COMB), пустая → маршрут без первичной операции,
# но с SHOT_BLAST (дробеструй есть у всех демо-артикулов).
_PREP_DRILL_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ALS1288",
        "name": "Профиль торцевой",
        "color": "серебро",
        "input_length_m": 1.8,
        "input_quantity": 300,
        "output_length_m": 1.8,
        "output_quantity": 300,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ALS1288",
        "name": "Профиль торцевой",
        "color": "серебро",
        "input_length_m": 1.8,
        "input_quantity": 150,
        "output_length_m": 1.8,
        "output_quantity": 150,
        "operation": "сверло",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ALS1288",
        "name": "Профиль торцевой",
        "color": "серебро",
        "input_length_m": 1.8,
        "input_quantity": 500,
        "output_length_m": 1.8,
        "output_quantity": 500,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ALS1288",
        "name": "Профиль торцевой",
        "color": "серебро",
        "input_length_m": 1.8,
        "input_quantity": 220,
        "output_length_m": 1.8,
        "output_quantity": 220,
        "operation": "сверло",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6323",
        "name": "Профиль для стеновой панели соединительный",
        "color": "черный",
        "input_length_m": 1.8,
        "input_quantity": 200,
        "output_length_m": 1.8,
        "output_quantity": 200,
        "operation": "сверло",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6323",
        "name": "Профиль для стеновой панели соединительный",
        "color": "черный",
        "input_length_m": 1.8,
        "input_quantity": 700,
        "output_length_m": 0.9,
        "output_quantity": 1400,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6323",
        "name": "Профиль для стеновой панели соединительный",
        "color": "черный",
        "input_length_m": 1.8,
        "input_quantity": 260,
        "output_length_m": 1.8,
        "output_quantity": 260,
        "operation": "сверло",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6323",
        "name": "Профиль для стеновой панели соединительный",
        "color": "черный",
        "input_length_m": 1.8,
        "input_quantity": 120,
        "output_length_m": 1.8,
        "output_quantity": 120,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2081",
        "name": "Универсальный стык",
        "color": "золото",
        "input_length_m": 1.35,
        "input_quantity": 400,
        "output_length_m": 1.35,
        "output_quantity": 400,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2081",
        "name": "Универсальный стык",
        "color": "золото",
        "input_length_m": 1.35,
        "input_quantity": 220,
        "output_length_m": 1.35,
        "output_quantity": 220,
        "operation": "сверло",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
)

_PREP_PRESS_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "АТ-6324",
        "name": "Профиль для стеновой панели торцевой",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 240,
        "output_length_m": 2.7,
        "output_quantity": 240,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6324",
        "name": "Профиль для стеновой панели торцевой",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 180,
        "output_length_m": 2.7,
        "output_quantity": 180,
        "operation": "гребенка",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6324",
        "name": "Профиль для стеновой панели торцевой",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 600,
        "output_length_m": 2.7,
        "output_quantity": 600,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6324",
        "name": "Профиль для стеновой панели торцевой",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 350,
        "output_length_m": 2.7,
        "output_quantity": 350,
        "operation": "гребенка",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "АТ-6324",
        "name": "Профиль для стеновой панели торцевой",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 280,
        "output_length_m": 2.7,
        "output_quantity": 280,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2972",
        "name": "Круглая труба 16мм",
        "color": "черный",
        "input_length_m": 3.0,
        "input_quantity": 900,
        "output_length_m": 3.0,
        "output_quantity": 900,
        "operation": "гребенка",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2972",
        "name": "Круглая труба 16мм",
        "color": "черный",
        "input_length_m": 3.0,
        "input_quantity": 450,
        "output_length_m": 3.0,
        "output_quantity": 450,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2972",
        "name": "Круглая труба 16мм",
        "color": "черный",
        "input_length_m": 3.0,
        "input_quantity": 160,
        "output_length_m": 3.0,
        "output_quantity": 160,
        "operation": "гребенка",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2972",
        "name": "Круглая труба 16мм",
        "color": "черный",
        "input_length_m": 3.0,
        "input_quantity": 300,
        "output_length_m": 3.0,
        "output_quantity": 300,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2972",
        "name": "Круглая труба 16мм",
        "color": "черный",
        "input_length_m": 3.0,
        "input_quantity": 520,
        "output_length_m": 3.0,
        "output_quantity": 520,
        "operation": "гребенка",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
)

_PREP_SHOT_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ALS1290",
        "name": "Профиль угловой",
        "color": "золото",
        "input_length_m": 0.9,
        "input_quantity": 260,
        "output_length_m": 0.9,
        "output_quantity": 260,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ALS1290",
        "name": "Профиль угловой",
        "color": "золото",
        "input_length_m": 0.9,
        "input_quantity": 190,
        "output_length_m": 0.9,
        "output_quantity": 190,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ALS1290",
        "name": "Профиль угловой",
        "color": "золото",
        "input_length_m": 0.9,
        "input_quantity": 520,
        "output_length_m": 0.9,
        "output_quantity": 520,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ALS1290",
        "name": "Профиль угловой",
        "color": "золото",
        "input_length_m": 0.9,
        "input_quantity": 310,
        "output_length_m": 0.9,
        "output_quantity": 310,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ALS1290",
        "name": "Профиль угловой",
        "color": "золото",
        "input_length_m": 0.9,
        "input_quantity": 140,
        "output_length_m": 0.9,
        "output_quantity": 140,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3077",
        "name": "ЮП-3077",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 420,
        "output_length_m": 2.7,
        "output_quantity": 420,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3077",
        "name": "ЮП-3077",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 880,
        "output_length_m": 2.7,
        "output_quantity": 880,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3077",
        "name": "ЮП-3077",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 150,
        "output_length_m": 1.35,
        "output_quantity": 300,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3077",
        "name": "ЮП-3077",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 230,
        "output_length_m": 0.9,
        "output_quantity": 690,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-3077",
        "name": "ЮП-3077",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 640,
        "output_length_m": 2.7,
        "output_quantity": 640,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "П/ф",
    },
)

# Перемешивание тройками — часть контракта: ровно так позиции блока разойдутся
# по трём участкам подготовки при круговом разборе.
PREP_PLAN_ROWS: tuple[dict[str, object], ...] = tuple(
    row
    for triple in zip(_PREP_DRILL_ROWS, _PREP_PRESS_ROWS, _PREP_SHOT_ROWS, strict=True)
    for row in triple
)


# Пары анодирования: один и тот же реальный артикул двумя строками, чтобы на
# печатном листе участка они сошлись в одну строку с разбивкой упаковки
# («Спанбонд 300 · Стрейч 200»). Длина пары — нормальная (готовая) длина
# артикула из каталога (``raw_length_mm IS NULL``), раскроя у пары нет: обе
# строки одного размера. Строки пары совпадают артикулом, цветом,
# длиной и первичной операцией, а различаются видом выпуска: «П/ф» → спанбонд,
# «ГП» → стрейч. Упаковочная операция выводится именно из вида выпуска —
# правило ``pack_types`` (``selection_rules.py``, ``lookup_field=output_kind``:
# «ГП» → ``PACK_STRETCH``, «П/ф» → ``PACK_SPUNBOND``); колонку «Упаковка» здесь
# никто не читает, поэтому в ней стоит реальный текст настоящего плана для этого
# же вида выпуска. Вид выпуска задаёт и маршрут: «ГП» заходит на пилу/упаковку,
# «П/ф» — нет, но анодирование есть в обоих.
_ANOD_SPUNBOND_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ЮП-2256",
        "name": "РП-АКП-18-10",
        "color": "золото",
        "input_length_m": 2.7,
        "input_quantity": 300,
        "output_length_m": 2.7,
        "output_quantity": 300,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2974",
        "name": "РП-АКП-10-12,5мм",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 500,
        "output_length_m": 2.7,
        "output_quantity": 500,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2976",
        "name": "Потайной профиль 8мм",
        "color": "медь",
        "input_length_m": 2.5,
        "input_quantity": 150,
        "output_length_m": 2.5,
        "output_quantity": 150,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
)

_ANOD_STRETCH_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ЮП-2256",
        "name": "РП-АКП-18-10",
        "color": "золото",
        "input_length_m": 2.7,
        "input_quantity": 200,
        "output_length_m": 2.7,
        "output_quantity": 200,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2974",
        "name": "РП-АКП-10-12,5мм",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 350,
        "output_length_m": 2.7,
        "output_quantity": 350,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2976",
        "name": "Потайной профиль 8мм",
        "color": "медь",
        "input_length_m": 2.5,
        "input_quantity": 260,
        "output_length_m": 2.5,
        "output_quantity": 260,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
)

# Строки пары идут подряд (спанбонд, стрейч) — так их и читает человек в фикстуре.
ANOD_PAIR_ROWS: tuple[dict[str, object], ...] = tuple(
    row
    for pair in zip(_ANOD_SPUNBOND_ROWS, _ANOD_STRETCH_ROWS, strict=True)
    for row in pair
)

# Парные артикулы: две пары из реального справочника пар. После снятия склейки
# (#312) пара — не одна позиция ``A+B``, а две самостоятельные позиции, по
# одной строке листа на компонент: утверждаются, выпускаются и идут по
# маршруту раздельно. Норма «количество на подвес» берётся у пары, поэтому
# печатный лист участка сводит обе позиции в один подвес («24×ЮП-2695 +
# 24×ЮП-2878»), хотя работают они раздельно.
#
# Норму пары берёт только позиция, которая пришла в паре: строка второго
# компонента на ту же нормальную длину соседним номером строки листа
# (``plan_import_service._pair_partner_row_is_adjacent``). Пара — не свойство
# артикула, а факт плана: одинокая строка артикула пары (базовая ``ЮП-2616``
# на 300 шт в ``PACKING_PLAN_ROWS`` — её партнёра в демо нет) считается
# обычной позицией по собственной норме артикула.
#
# Пары и ручные нормы — из миграции 058 (``product_pairs.quantity_per_hanger``):
# ЮП-2604↔ЮП-2616 с N 30 и ЮП-2695↔ЮП-2878 с N 24. Нормы в справочнике жили
# на сырьевой длине 2750 мм; демо планирует те же артикулы на их общей
# нормальной длине 2,7 м, поэтому демо-норма пишется на тот же ключ, что и
# длина строки (ADR-0028: пара нормируется одной общей длиной).
#
# Количества строк кратны N — иначе импорт округлил бы их вниз и фикстура
# разошлась бы с планом. От строк базового блока те же артикулы отличаются
# количеством: одинаковые строки импорт склеил бы по fingerprint в одну
# позицию.
#
# Количества обеих сторон пары РАВНЫ (#67: пара — единая загрузка
# ``N×A + N×B``): подвес заполняется парой целиком, поэтому 210/180 — это
# план, в котором одна сторона пары заведомо не влезает в свои подвесы.
PAIR_ARTICLE_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ЮП-2604",
        # Настоящего файла каталога в репозитории нет, и имя ЮП-2604
        # демо берёт у партнёра по паре — ровно так же этот артикул назван в
        # e2e пары 2604/2616 (frontend/e2e/pair-article-cycle.spec.ts).
        "name": "Кант универсальный 47мм 2,7 анод черный мат",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 210,
        "output_length_m": 2.7,
        "output_quantity": 210,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2616",
        "name": "Кант универсальный 47мм 2,7 анод черный мат",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 210,
        "output_length_m": 2.7,
        "output_quantity": 210,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
    },
    {
        "sku": "ЮП-2878",
        "name": "Угол со скрытым креплением 40*22 2,7 анод.черный матовый",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 240,
        "output_length_m": 0.9,
        "output_quantity": 720,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
    {
        "sku": "ЮП-2695",
        "name": "Накладка угла со скрытым креплением 40х22 ЮП-2695 2,75 под анод",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 240,
        "output_length_m": 0.9,
        "output_quantity": 720,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
    },
)

#: Ручные нормы подвеса демо-пар: (артикул A, артикул B, длина строки, N).
#: Ключ ``N`` — длина в метрах, она же длина строки пары в листе.
PAIR_NORMS: tuple[tuple[str, str, float, int], ...] = (
    ("ЮП-2604", "ЮП-2616", 2.7, 30),
    ("ЮП-2695", "ЮП-2878", 2.7, 24),
)

# Строки, оставленные в незакрытых состояниях: план цеха должен показывать не
# только «всё в работе», но и работу, до которой ещё не дошли — неутверждённые
# позиции и утверждённые без релиза. Артикулы намеренно повторяют строки
# базового блока: в живом плане один профиль планируется несколькими строками,
# и повтор артикула на доске — обычное дело. От базовой строки новая отличается
# количеством, иначе импорт склеил бы их по fingerprint.
#
# Неутверждённых строк заметно больше, чем утверждённых без релиза, и это не
# прихоть фикстуры: рабочий список планировщика на экране «План» — это позиции
# в статусе ``draft``/``invalid``/``valid`` (``/production-plans/all-positions``),
# всё остальное оттуда скрыто. С двумя-тремя такими строками экран выглядит
# сломанным — план есть, а показывать нечего.
#
# ``lifecycle`` читает сидер (см. ``LIFECYCLE_*``) и в лист не попадает.
PENDING_PLAN_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ЮП-460",
        "name": "РП-АКП-03 2,7 м анод.медь матов",
        "color": "медь",
        "input_length_m": 2.7,
        "input_quantity": 200,
        "output_length_m": 2.7,
        "output_quantity": 200,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        "sku": "АТ-7314",
        "name": "РП-АКП-03-12,5 2,7 м анод.шампань, матов",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 450,
        "output_length_m": 2.7,
        "output_quantity": 450,
        "operation": "окно",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        "sku": "АТ-4863",
        "name": "РП-АКП-01 2,7 м анод.шампань, матов",
        "color": "шампань",
        "input_length_m": 2.7,
        "input_quantity": 260,
        "output_length_m": 2.7,
        "output_quantity": 260,
        "operation": "окно",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        "sku": "АТ-4892",
        "name": "РП-АКП-09 2,7 м анод.серебро, матов",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 620,
        "output_length_m": 2.7,
        "output_quantity": 620,
        "operation": "окно",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        "sku": "ЮП-3168",
        "name": "Стык 33 мм на клеевой основе 2,7 анод.титан матовый",
        "color": "титан",
        "input_length_m": 2.7,
        "input_quantity": 80,
        "output_length_m": 0.9,
        "output_quantity": 240,
        "operation": "",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        "sku": "АТ-7121",
        "name": "Стык с дюбелем 30 мм 2,7   анод. серебро матовы",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 240,
        "output_length_m": 0.9,
        "output_quantity": 720,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        "sku": "ЮП-3485",
        "name": "РП-АКП-11 2,7 м анод.золото Матов",
        "color": "золото",
        "input_length_m": 2.7,
        "input_quantity": 330,
        "output_length_m": 2.7,
        "output_quantity": 330,
        "operation": "окно",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
        "lifecycle": LIFECYCLE_APPROVED,
    },
    {
        "sku": "ЮП-2083",
        "name": "Стык 38 мм. 2,7   анод.серебро, матовый",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 260,
        "output_length_m": 2.7,
        "output_quantity": 260,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_APPROVED,
    },
    # Парная строка в неутверждённых: те же два артикула первой пары, вторая
    # партия. Так видно, что норма подвеса у пары одна и на экране планировщика
    # тоже: обе строки несут N этой пары, хотя пара в ``PAIR_NORMS`` заведена
    # один раз. Количества кратны N и равны между собой (#67: пара — единая
    # загрузка ``N×A + N×B``); от выпущенной партии отличаются, иначе импорт
    # склеил бы строки по fingerprint.
    {
        "sku": "ЮП-2604",
        "name": "Кант универсальный 47мм 2,7 анод черный мат",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 270,
        "output_length_m": 2.7,
        "output_quantity": 270,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        "sku": "ЮП-2616",
        "name": "Кант универсальный 47мм 2,7 анод черный мат",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 270,
        "output_length_m": 2.7,
        "output_quantity": 270,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    # Распил одного входа на две длины: строки 35–36 июньского плана. По
    # ADR-0003 группа строк — это ОДНА позиция плана: вход объединён на всю
    # группу, выходы идут построчно. Здесь вход один — 100 шт по 2,7 м, —
    # а выходов два: 0,9 м и 1,8 м. Баланс материала сходится ровно:
    # 100 × 2,7 = 270 м, из них 0,9 × 100 = 90 м и 1,8 × 100 = 180 м.
    # На пиле у такой позиции одно задание на вход, дальше по маршруту оно
    # раздваивается по двум длинам — отдельных позиций здесь не создаётся.
    # Это не пара: `product_pairs` артикула ЮП-2627 не касается.
    {
        "sku": "ЮП-2627",
        "name": "Угол 21*21  2,7   анод. серебро мат",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 0.9,
        "output_quantity": 100,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        "sku": "ЮП-2627",
        "name": "Угол 21*21  2,7   анод. серебро мат",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 100,
        # Продолжение группы: своего входного количества у строки в файле нет,
        # вход объединён на группу (ADR-0003, #279).
        "input_continuation": True,
        "output_length_m": 1.8,
        "output_quantity": 100,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_DRAFT,
    },
)

# Непарный вариант той же пары: строки 10 и 11 «Плана март 26 03» реального
# файла заказчика (``excel/01-09.2026_01_Упаковочная карта (план РП).xlsx.xls``),
# реализованные без пары. В файле это одна пара: первая строка (ЮП-2616) несёт
# наименование, вторая (ЮП-2604) приходит с пустой ячейкой — строки объединены
# общим наименованием, и по нему пару и опознают. Здесь те же две строки едут
# самостоятельными артикулами, у каждой своё наименование: «Кант универсальный
# 26мм» — так ЮП-2616 назван в файле, когда планируется сам по себе (строки
# 119–125, «составная часть для ЮП 3098/3158»), «Кант универсальный 29мм» —
# карточка каталога ЮП-2604 (в самом файле этот артикул наименования не получает
# вовсе: он там всегда вторая строка пары).
#
# Непарность — не только в наименовании, и длина тут ни при чём: обе строки идут
# на той же 2,7 м, что и пара. Считаются они своей нормой, а не парной, через
# ключ ``own_norm``: сидер ставит её ручным override позиции — тем же полем
# ``source_payload.quantity_per_hanger``, которое пишет экран «План» в поле
# «Кол-во на подвес», и той же рукой, что UI (пока позиция черновик, до релиза).
# Норма «количество на подвес» у артикула пары иначе берётся из ``product_pairs``
# (на подвесе едут оба компонента, #312), и на 2,7 м любая строка ЮП-2604
# считалась бы парой — override резолвер ставит выше пары
# (``plan_position_hanger``: позиция с положительным override считается
# одиночной), поэтому строка считает сама по себе.
#
# ``own_norm`` — та норма, с которой строка поехала бы без пары: 60 у ЮП-2604 и
# 62 у ЮП-2616. Числа не выдуманы — это авто-расчёт артикула на этой длине по
# геометрии карточки заказчика (79,3 × 26,05 и 67,2 × 26,15 мм). В чистой БД демо
# заводит артикулы само и геометрии у них нет, поэтому фикстура задаёт норму явно
# — как её задал бы планировщик в поле «Кол-во на подвес». Количества кратны 30
# (парной норме, по которой считает импорт: строки идут соседями и до override он
# видит их парой): 240 — это 4 подвеса по норме 60 у ЮП-2604 и 4 подвеса по норме
# 62 у ЮП-2616 (240 на 62 не делится — импорт и печать считают подвесы вверх).
#
# Строки выпущены (в отличие от парных строк второй партии в ``PENDING_PLAN_ROWS``
# с общим наименованием): задание непарной строки тоже непарное — своя норма,
# свой счёт подвесов, и на печати участка такая строка стоит отдельно, а не
# внутри группы пары.
#
# Количества не совпадают ни с одной другой строкой этих артикулов: fingerprint
# (SKU, количество, цвет, длины, операция, упаковка, вид выпуска) наименование не
# включает, и строка с тем же количеством была бы отброшена импортом как
# дубликат, а не добавлена второй позицией.
UNPAIRED_PAIR_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ЮП-2604",
        "name": "Кант универсальный 29мм",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 240,
        "output_length_m": 2.7,
        "output_quantity": 240,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
        "own_norm": 60,
        "lifecycle": LIFECYCLE_RELEASED,
    },
    {
        "sku": "ЮП-2616",
        "name": "Кант универсальный 26мм",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 240,
        "output_length_m": 2.7,
        "output_quantity": 240,
        "operation": "",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "П/ф",
        "own_norm": 62,
        "lifecycle": LIFECYCLE_RELEASED,
    },
)

# Четвёртый план — 2 позиции для показа «Отправки» на штатной форме маршрута,
# кончающегося складом ГП (ADR-0092). Без раскроя: резка уже показана на
# упаковочном плане и ламинации, а здесь важна финальная производственная
# стадия PACKING и адресат FINISHED_STOCK.
FINISHED_STOCK_PLAN_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ДЕМО-ФС-1",
        "name": "Профиль финального выпуска 1",
        "color": "серебро",
        "input_length_m": 2.7,
        "input_quantity": 120,
        "output_length_m": 2.7,
        "output_quantity": 120,
        "operation": "сверло",
        "packing": "поф, красная этикетка РП 23*150 на каждый профиль и белая этикетка 58*",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_RELEASED,
    },
    {
        "sku": "ДЕМО-ФС-2",
        "name": "Профиль финального выпуска 2",
        "color": "черный",
        "input_length_m": 2.7,
        "input_quantity": 80,
        "output_length_m": 2.7,
        "output_quantity": 80,
        "operation": "сверло",
        "packing": "смотка спанбондом поштучно в пачке 10 штук",
        "kind": "ГП",
        "lifecycle": LIFECYCLE_RELEASED,
    },
)

# Полный вход демо-импорта первого плана: базовый «Упаковочный план» + строки
# подготовки + пары анодирования + парные артикулы + незакрытые строки +
# непарный вариант пары.
DEMO_PLAN_ROWS: tuple[dict[str, object], ...] = (
    PACKING_PLAN_ROWS
    + PREP_PLAN_ROWS
    + ANOD_PAIR_ROWS
    + PAIR_ARTICLE_ROWS
    + PENDING_PLAN_ROWS
    + UNPAIRED_PAIR_ROWS
)

# Второй набор плана — лист «Плана подготовительного участка» (#313). Шаблон
# короче: у него одна длина и одно количество (без входа и раскроя), зато
# своя колонка операций, из которой правила профиля собирают три варианта
# маршрута: сверловка, пресс (окно/гребенка) и чистый дробеструй.
_PREP_STAGE_HEADERS = [
    "Артикул",
    "Наименование",
    "Цвет",
    "Операция",
    "Длина, м",
    "Кол-во, шт",
    "Примечание",
]

# Шесть строк — по две на каждый вариант маршрута подготовительного профиля.
# Артикулы и длины те же, что у строк блока подготовки первого плана: в цехе
# это те же профисы, просто план ведётся другим листом и до отгрузки не идёт.
PREP_STAGE_PLAN_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "ALS1288",
        "name": "Профиль торцевой",
        "color": "серебро",
        "operation": "сверло",
        "length_m": 1.8,
        "quantity": 300,
        "lifecycle": LIFECYCLE_RELEASED,
    },
    {
        "sku": "ЮП-2081",
        "name": "Универсальный стык",
        "color": "золото",
        "operation": "сверло",
        "length_m": 1.35,
        "quantity": 220,
        "lifecycle": LIFECYCLE_RELEASED,
    },
    {
        "sku": "АТ-6324",
        "name": "Профиль для стеновой панели торцевой",
        "color": "серебро",
        "operation": "окно",
        "length_m": 2.7,
        "quantity": 240,
        "lifecycle": LIFECYCLE_RELEASED,
    },
    {
        "sku": "ЮП-2972",
        "name": "Круглая труба 16мм",
        "color": "черный",
        "operation": "гребенка",
        "length_m": 3.0,
        "quantity": 450,
        "lifecycle": LIFECYCLE_RELEASED,
    },
    {
        # Пустая операция — вариант «только дробеструй»: маршрут без сверловки
        # и без пресса. Позиция остаётся неутверждённой, как свежий импорт.
        "sku": "ALS1290",
        "name": "Профиль угловой",
        "color": "золото",
        "operation": "",
        "length_m": 0.9,
        "quantity": 260,
        "lifecycle": LIFECYCLE_DRAFT,
    },
    {
        # Утверждён без релиза: позиция есть, задания ещё не создавались.
        "sku": "ЮП-3077",
        "name": "ЮП-3077",
        "color": "шампань",
        "operation": "",
        "length_m": 2.7,
        "quantity": 420,
        "lifecycle": LIFECYCLE_APPROVED,
    },
)

# Третий план — «План ламинации» (#491): 20 строк по 12 карточкам. Порядок
# строк — контракт демо: он вместе с ``_GROUP_TARGET_SECTIONS`` раскладывает
# позиции по этапам (ламинация → сверловка → пила → упаковка) и по режимам
# (закрыто 15% / в работе 35% / ждёт выдачи 50%). Поэтому на самой ламинации
# всегда есть и завершённые, и частично выполненные, и ждущие выдачи задания.
# Цвета — из полного скана ОСВ: 25 старых цветов + 012 «дуб вайт»,
# 314 «графит», 621 «вяз каньон» (#505).
LAMINATION_PLAN_ROWS: tuple[dict[str, object], ...] = (
    {
        "sku": "70",
        "name": "Порог алюм. 70",
        "color": "дуб",
        "lam_operation": "LAM_017",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 0.9,
        "output_quantity": 300,
        "operation": "сверловка",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "72",
        "name": "Порог алюм. 72",
        "color": "дуб натуральный",
        "lam_operation": "LAM_018",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 1.35,
        "output_quantity": 200,
        "operation": "сверловка",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "120",
        "name": "Порог алюм. 120",
        "color": "ясень темный",
        "lam_operation": "LAM_408",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 1.8,
        "output_quantity": 150,
        "operation": "",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "2212",
        "name": "Порог алюм. 2212",
        "color": "дуб светлый",
        "lam_operation": "LAM_415",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "318",
        "name": "Порог алюм. 318",
        "color": "дуб грэй",
        "lam_operation": "LAM_614",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 0.9,
        "output_quantity": 300,
        "operation": "сверловка",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "664",
        "name": "Порог алюм. 664",
        "color": "дуб вайт",
        "lam_operation": "LAM_012",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 1.35,
        "output_quantity": 200,
        "operation": "сверловка",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "110",
        "name": "Порог алюм. 110",
        "color": "клен северный",
        "lam_operation": "LAM_301",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 1.8,
        "output_quantity": 150,
        "operation": "",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "314",
        "name": "Порог алюм. 314",
        "color": "графит",
        "lam_operation": "LAM_314",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "3326",
        "name": "Порог алюм. 3326",
        "color": "вяз каньон",
        "lam_operation": "LAM_621",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 0.9,
        "output_quantity": 300,
        "operation": "сверловка",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "3414",
        "name": "Порог алюм. 3414",
        "color": "дуб античный",
        "lam_operation": "LAM_418",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 1.35,
        "output_quantity": 200,
        "operation": "сверловка",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "60",
        "name": "Порог алюм. 60",
        "color": "ясень белый",
        "lam_operation": "LAM_409",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 1.8,
        "output_quantity": 150,
        "operation": "",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "80",
        "name": "Порог алюм. 80",
        "color": "орех темный",
        "lam_operation": "LAM_310",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "70",
        "name": "Порог алюм. 70",
        "color": "дуб тобакко",
        "lam_operation": "LAM_620",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 0.9,
        "output_quantity": 300,
        "operation": "сверловка",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "72",
        "name": "Порог алюм. 72",
        "color": "дуб ваниль",
        "lam_operation": "LAM_616",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 1.35,
        "output_quantity": 200,
        "operation": "сверловка",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "120",
        "name": "Порог алюм. 120",
        "color": "дуб золотой",
        "lam_operation": "LAM_417",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 1.8,
        "output_quantity": 150,
        "operation": "",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "2212",
        "name": "Порог алюм. 2212",
        "color": "дуб античный",
        "lam_operation": "LAM_418",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "поф, этикетка",
        "kind": "ГП",
    },
    {
        "sku": "318",
        "name": "Порог алюм. 318",
        "color": "дуб беленый",
        "lam_operation": "LAM_617",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "смотка спанбондом",
        "kind": "П/ф",
    },
    {
        "sku": "664",
        "name": "Порог алюм. 664",
        "color": "дуб тобакко",
        "lam_operation": "LAM_620",
        "input_length_m": 1.8,
        "input_quantity": 100,
        "output_length_m": 1.8,
        "output_quantity": 100,
        "operation": "",
        "packing": "смотка спанбондом",
        "kind": "П/ф",
    },
    {
        "sku": "70",
        "name": "Порог алюм. 70",
        "color": "дуб натуральный",
        "lam_operation": "LAM_018",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "смотка спанбондом",
        "kind": "П/ф",
    },
    {
        "sku": "72",
        "name": "Порог алюм. 72",
        "color": "дуб каньон",
        "lam_operation": "LAM_619",
        "input_length_m": 2.7,
        "input_quantity": 100,
        "output_length_m": 2.7,
        "output_quantity": 100,
        "operation": "",
        "packing": "смотка спанбондом",
        "kind": "П/ф",
    },
)

# Группы прогона: строки одной группы делят круг участков и попадают в дневные
# планы одних и тех же участков. Разбор строки в группу идёт по её содержимому,
# а не по артикулу: артикул намеренно повторяется между блоками (пары
# анодирования против базовых строк, незакрытые строки против тех же базовых
# артикулов, непарный вариант пары против парного), и разбор по SKU отправлял бы
# их в чужую группу.
_ROW_GROUPS: tuple[tuple[str, tuple[dict[str, object], ...]], ...] = (
    ("prep", PREP_PLAN_ROWS),
    ("anod", ANOD_PAIR_ROWS),
    ("pair", PAIR_ARTICLE_ROWS),
    ("unpaired", UNPAIRED_PAIR_ROWS),
    ("pending", PENDING_PLAN_ROWS),
    ("run", PACKING_PLAN_ROWS),
    ("lamination", LAMINATION_PLAN_ROWS),
    ("finished_stock", FINISHED_STOCK_PLAN_ROWS),
)

#: Круг участков каждой группы прогона. Обе стороны каждой пары парных
#: артикулов останавливаются на анодировании (T-14) — как у пар анодирования:
#: иначе партнёры уезжают на разные стадии (например, ЮП-2695 на пилу), и на
#: печати участка пара не сходится. Непарный вариант и незакрытые строки
#: этот круг не получают: непара — самостоятельная строка, а у незакрытых
#: нет заданий.
_GROUP_TARGET_SECTIONS: dict[str, tuple[str, ...]] = {
    "run": DEMO_RUN_SECTION_CODES,
    "prep": DEMO_PREP_SECTION_CODES,
    "anod": DEMO_ANOD_SECTION_CODES,
    "pair": DEMO_ANOD_SECTION_CODES,
    "unpaired": DEMO_RUN_SECTION_CODES,
    "pending": DEMO_RUN_SECTION_CODES,
    "prep_stage": DEMO_PREP_SECTION_CODES,
    "lamination": ("LAMINATION", "DRILLING", "SAWING", "PACKING"),
    "finished_stock": ("PACKING",),
}

def _row_group(row: Mapping[str, object]) -> str:
    """Группа прогона строки листа по блоку фикстуры, которому она принадлежит."""
    for name, block in _ROW_GROUPS:
        if row in block:
            return name
    raise RuntimeError(
        f"Строка демо-плана вне блоков фикстуры: {dict(row)!r}. Добавь её в один из "
        f"{[name for name, _ in _ROW_GROUPS]} — иначе позиция не попадёт ни в одну группу."
    )


def _lifecycle_of(row: Mapping[str, object]) -> str:
    """Состояние, в котором сид оставляет позицию строки. По умолчанию — релиз."""
    value = str(row.get("lifecycle") or LIFECYCLE_RELEASED)
    if value not in LIFECYCLES:
        raise RuntimeError(f"Неизвестное состояние строки {row.get('sku')!r}: {value!r}")
    return value


def _plan_workbook(rows: Iterable[Mapping[str, object]]) -> bytes:
    """Собрать «Упаковочный план» в памяти — тот же вход, что у xlsx-импорта."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "totalplan"
    for _ in range(3):
        ws.append([])
    ws.append(list(_PLAN_HEADERS))
    for row in rows:
        # Строка-продолжение группы (ADR-0003): входного количества в файле у
        # неё нет — вход объединён на всю группу, а сама строка несёт ещё один
        # выход. Импорт по этому признаку собирает группу в ОДНУ позицию с
        # несколькими выходами; с собственным количеством в каждой строке он
        # сделал бы из распила две самостоятельные операции.
        is_continuation = bool(row.get("input_continuation"))
        ws.append(
            [
                row["sku"],
                "ТЗ",
                row["name"],
                0,
                row["color"],
                "" if is_continuation else row["input_quantity"],
                row["input_length_m"],
                row["operation"],
                row["packing"],
                "",
                row["output_length_m"],
                row["output_quantity"],
                row["output_quantity"],
                0,
                row["kind"],
                "",
            ]
        )
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def _prep_stage_workbook(rows: Iterable[Mapping[str, object]]) -> bytes:
    """Собрать «План подготовительного участка» в памяти — тот же вход, что и у
    живого xlsx-импорта этого шаблона: три пустые строки, затем шапка из семи
    колонок. Длина обязательна — без неё позиция остаётся без габаритов."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "prepplan"
    for _ in range(3):
        ws.append([])
    ws.append(list(_PREP_STAGE_HEADERS))
    for row in rows:
        ws.append(
            [
                row["sku"],
                row["name"],
                row["color"],
                row["operation"],
                row["length_m"],
                row["quantity"],
                f"{DEMO_PLAN_MARKER}: {row.get('note', '')}".strip(),
            ]
        )
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


async def _ensure_length(db: AsyncSession, product: Product, length_mm: float, *, primary: bool) -> bool:
    """Добавить длину в канон продукта; ``primary`` переносит нормативную отметку
    на неё (в БД она одна на продукт), поэтому старая снимается."""
    target = await db.scalar(
        select(ProductLength).where(
            ProductLength.product_id == product.id, ProductLength.length_mm == length_mm
        )
    )
    if target is None:
        target = ProductLength(
            product_id=product.id,
            length_mm=length_mm,
            raw_length_mm=length_mm if primary else None,
            is_primary=False,
        )
        db.add(target)
        await db.flush()
        created = True
    else:
        created = False
    if not primary:
        return created
    current = await db.scalar(
        select(ProductLength).where(
            ProductLength.product_id == product.id, ProductLength.is_primary.is_(True)
        )
    )
    if current is not None and current.id != target.id:
        current.is_primary = False
        # Частичный уникальный индекс проверяется на каждую строку сразу, поэтому
        # снятие отметки должно уйти в БД до её установки на целевой длине.
        await db.flush()
    target.is_primary = True
    target.raw_length_mm = length_mm
    await db.flush()
    return created


async def _upsert_product(db: AsyncSession, row: Mapping[str, object]) -> tuple[Product, bool]:
    """Заводит артикул строки в каталоге. ``True`` — артикул создан заново."""
    sku = str(row["sku"])
    product = await db.scalar(select(Product).where(Product.sku == sku))
    if product is not None:
        # Артикул уже есть в каталоге (в т.ч. выведенный из оборота) —
        # импорт отбрасывает неактивные позиции, поэтому реактивируем.
        product.is_active = True
        product.is_catalog_item = True
        return product, False
    product = Product(
        sku=sku,
        name=str(row["name"]),
        type=ProductType.finished_good,
        unit="pcs",
        is_active=True,
        is_catalog_item=True,
        alloy="6063",
        color=str(row["color"]),
    )
    db.add(product)
    await db.flush()
    return product, True


async def _ensure_products(db: AsyncSession, rows: Iterable[Mapping[str, object]]) -> dict[str, int]:
    """Upsert артикулов плана вместе с их каноном длин (вход + выход раскроя)."""
    stats = {"products": 0, "lengths": 0}
    for row in rows:
        product, created = await _upsert_product(db, row)
        stats["products"] += int(created)
        for value, primary in ((row["input_length_m"], True), (row["output_length_m"], False)):
            if await _ensure_length(db, product, round(float(value) * 1000), primary=primary):
                stats["lengths"] += 1
    return stats


async def _ensure_prep_stage_products(
    db: AsyncSession, rows: Iterable[Mapping[str, object]]
) -> dict[str, int]:
    """Upsert артикулов подготовительного плана: у них одна длина, а не вход и
    выход, поэтому канон длин трогается один раз на строку."""
    stats = {"products": 0, "lengths": 0}
    for row in rows:
        product, created = await _upsert_product(db, row)
        stats["products"] += int(created)
        if await _ensure_length(db, product, round(float(row["length_m"]) * 1000), primary=True):
            stats["lengths"] += 1
    return stats


async def _ensure_lamination_products(
    db: AsyncSession, rows: Iterable[Mapping[str, object]]
) -> dict[str, int]:
    """Upsert карточек и длин плана ламинации, не трогая текущий канон длин.

    В отличие от ``_ensure_products``, эта функция **не** переставляет
    ``is_primary`` и не перезаписывает ``raw_length_mm``: у ``70``/``72`` уже
    есть сырьевая 2750, у ``120``/``2212`` основная длина 2550/2500. Демо
    добавляет только недостающие длины и ставит флаг «Ламинируется», иначе
    один прогон сида переписывал бы производственный справочник.
    """
    stats = {"products": 0, "lengths": 0, "flags": 0}
    flag = await db.scalar(select(ProcessingFlag).where(ProcessingFlag.code == "is_laminated"))
    if flag is None:
        raise RuntimeError("Флаг is_laminated не засеян — выполните `npm run db:seed`")
    seen_products: set[str] = set()
    for row in rows:
        sku = str(row["sku"])
        product = await db.scalar(select(Product).where(Product.sku == sku))
        if product is None:
            product = Product(
                sku=sku,
                name=str(row["name"]),
                type=ProductType.component,
                unit="pcs",
                is_active=True,
                is_catalog_item=True,
                alloy="6063",
                color=str(row["color"]),
            )
            db.add(product)
            await db.flush()
            stats["products"] += 1
        else:
            product.is_active = True
            product.is_catalog_item = True

        lengths = (
            await db.scalars(select(ProductLength).where(ProductLength.product_id == product.id))
        ).all()
        existing = {round(float(length.length_mm)) for length in lengths}
        for value in (row["input_length_m"], row["output_length_m"]):
            length_mm = round(float(value) * 1000)
            if length_mm in existing:
                continue
            db.add(
                ProductLength(
                    product_id=product.id,
                    length_mm=length_mm,
                    raw_length_mm=None,
                    is_primary=False,
                )
            )
            await db.flush()
            existing.add(length_mm)
            stats["lengths"] += 1

        primary = await db.scalar(
            select(ProductLength).where(
                ProductLength.product_id == product.id,
                ProductLength.is_primary.is_(True),
            )
        )
        if primary is None:
            target = await db.scalar(
                select(ProductLength).where(
                    ProductLength.product_id == product.id,
                    ProductLength.length_mm == 2700,
                )
            )
            if target is None:
                target = await db.scalar(
                    select(ProductLength)
                    .where(ProductLength.product_id == product.id)
                    .order_by(ProductLength.length_mm.desc())
                    .limit(1)
                )
            if target is not None:
                target.is_primary = True
                if round(float(target.length_mm)) == 2700:
                    target.raw_length_mm = 2750
                await db.flush()

        if sku in seen_products:
            continue
        seen_products.add(sku)
        linked = await db.scalar(
            select(ProductProcessingFlag).where(
                ProductProcessingFlag.product_id == product.id,
                ProductProcessingFlag.flag_id == flag.id,
            )
        )
        if linked is None:
            db.add(ProductProcessingFlag(product_id=product.id, flag_id=flag.id))
            await db.flush()
            stats["flags"] += 1
    return stats


def _lamination_stock_totals(rows: Iterable[Mapping[str, object]]) -> dict[tuple[str, int], Decimal]:
    """Сырьё под план ламинации: сумма входов по ``SKU + длина`` + 20 %.

    Баланс ключуется парой «артикул + габарит», поэтому две строки одного
    артикула на одной длине тянут из одной партии. Запас в 20 % оставляет на
    складе видимый остаток после прогона маршрута, а не обнуляет его.
    """
    totals: dict[tuple[str, int], Decimal] = {}
    for row in rows:
        key = (str(row["sku"]), round(float(row["input_length_m"]) * 1000))
        totals[key] = totals.get(key, Decimal(0)) + Decimal(str(row["input_quantity"]))
    return {
        key: (quantity * Decimal("1.2")).to_integral_value(rounding=ROUND_CEILING)
        for key, quantity in totals.items()
    }


async def _preseed_lamination_stock(
    db: AsyncSession,
    *,
    rows: Iterable[Mapping[str, object]],
    section: Section,
    actor: User,
) -> dict[str, object]:
    """Положить сырьё под план ламинации ДО построения маршрута.

    Идёт тем же путём импорта остатков, что и живая форма: остаток попадает в
    проводки, баланс и историю импорта. ``completed_operations=""`` — явное
    «операций ещё нет», ровно та группа, которую ищет выдача первого этапа
    (``_ensure_source_stock``); поэтому маршрут расходует именно эту партию,
    а не добирает её через ``MANUAL_IN`` сверху.
    """
    totals = _lamination_stock_totals(rows)
    by_sku = {str(row["sku"]): str(row["name"]) for row in rows}
    items: list[RemainderItem] = []
    for index, ((sku, length_mm), quantity) in enumerate(totals.items(), start=1):
        dimensions = {"length_mm": length_mm}
        items.append(
            RemainderItem(
                source_row_number=index,
                sku=sku,
                quantity=float(quantity),
                comment=f"{DEMO_PLAN_MARKER}: сырьё под план ламинации",
                product_id=None,
                product_name=by_sku.get(sku),
                status="valid",
                errors=[],
                raw_values=[],
                completed_operations_raw="",
                dimensions=dimensions,
                dimensions_label=format_dimensions(dimensions),
            )
        )
    result = await apply_remainders_import(
        db,
        location_id=section.id,
        items=items,
        user=actor,
        skip_invalid=False,
        sheet_name=f"{DEMO_PLAN_MARKER}: сырьё под план ламинации",
    )
    if not result.success:
        raise RuntimeError(f"Импорт сырья под ламинацию не прошёл: {result.errors[:5]}")
    return {
        "items": len(items),
        "imported": result.imported_count,
        "quantities": {f"{sku}/{length}": int(quantity) for (sku, length), quantity in totals.items()},
    }


async def _import_lamination_finished_stock(
    db: AsyncSession,
    *,
    rows: Iterable[Mapping[str, object]],
    section: Section,
    actor: User,
) -> dict[str, int]:
    """Витрина готовой продукции: 12 карточек × 0,9/2,7 м, по 120 шт.

    Партии не участвуют в заданиях и остаются на ``FINISHED_STOCK``. Признак
    пройденных операций — полный маршрут выбранного цвета, чтобы складской
    экран показывал готовую продукцию, а не «не зафиксировано».
    """
    decoration = {str(row["sku"]): str(row["lam_operation"]) for row in rows}
    items: list[RemainderItem] = []
    for index, (sku, lam_operation) in enumerate(sorted(decoration.items()), start=1):
        for length_mm, saw_operation in ((900, "SAW_0900"), (2700, "SAW")):
            stages = [
                {"operation_code": lam_operation, "operation_name": lam_operation},
                {"operation_code": "DRILL", "operation_name": "Сверловка"},
                {"operation_code": saw_operation, "operation_name": saw_operation},
                {"operation_code": "PACK", "operation_name": "Упаковка"},
            ]
            dimensions = {"length_mm": length_mm}
            items.append(
                RemainderItem(
                    source_row_number=index,
                    sku=sku,
                    quantity=120.0,
                    comment=f"{DEMO_PLAN_MARKER}: готовая продукция ламинации",
                    product_id=None,
                    product_name=None,
                    status="valid",
                    errors=[],
                    raw_values=[],
                    completed_stages=stages,
                    dimensions=dimensions,
                    dimensions_label=format_dimensions(dimensions),
                )
            )
    result = await apply_remainders_import(
        db,
        location_id=section.id,
        items=items,
        user=actor,
        skip_invalid=False,
        sheet_name=f"{DEMO_PLAN_MARKER}: готовая продукция ламинации",
    )
    if not result.success:
        raise RuntimeError(f"Импорт готовой продукции ламинации не прошёл: {result.errors[:5]}")
    return {"items": len(items), "imported": result.imported_count}


async def _ensure_product_pairs(db: AsyncSession) -> tuple[int, int]:
    """Завести демо-пары в ``product_pairs`` с ручной нормой на общей длине.

    Пара в справочнике пар — то, из-за чего позиции пары перестают быть
    независимыми: норма «количество на подвес» берётся у пары, и обе позиции
    печатаются одним подвесом. Заводить пару нужно до импорта — иначе строки
    пары импортируются как обычные одиночные артикулы и норма не доедет.

    Артикулы и их нормальная длина заводятся здесь же, а не только строкой
    плана: пара в справочнике неполна без обеих сторон, а срез фикстуры
    (тесты) может вообще не содержать строк пары.

    Если пара уже есть (импорт каталога), демо дописывает свою норму в неё, а
    не плодит вторую: ``product_pairs`` запрещает две записи на одну пару, а
    резолвер берёт первую по порядку строк. Норма пишется на ключе длины
    строки пары (``_length_key``), а не на сырьевой 2750 мм из миграции 058:
    пара нормируется той длиной, на которой план совпадает с нормальными
    длинами обоих артикулов (ADR-0028).
    """
    rows_by_sku = {str(row["sku"]): row for row in PAIR_ARTICLE_ROWS}
    pairs = products = 0
    for sku_a, sku_b, length_m, per_hanger in PAIR_NORMS:
        pair_products: list[Product] = []
        for sku in (sku_a, sku_b):
            row = rows_by_sku.get(sku)
            if row is None:
                raise RuntimeError(
                    f"Артикул {sku} есть в PAIR_NORMS, но нет в PAIR_ARTICLE_ROWS"
                )
            product, created = await _upsert_product(db, row)
            products += int(created)
            await _ensure_length(
                db, product, round(float(row["input_length_m"]) * 1000), primary=True
            )
            pair_products.append(product)
        # Канонический порядок пары — product_a_id < product_b_id (ADR-0023).
        first, second = sorted(pair_products, key=lambda product: product.id)
        pair = await db.scalar(
            select(ProductPair).where(
                ProductPair.product_a_id == first.id,
                ProductPair.product_b_id == second.id,
            )
        )
        if pair is None:
            pair = ProductPair(product_a_id=first.id, product_b_id=second.id, quantity_per_hanger={})
            db.add(pair)
            await db.flush()
            pairs += 1
        norms = dict(pair.quantity_per_hanger or {})
        norms[_length_key(round(length_m * 1000))] = {"auto": None, "manual": per_hanger}
        pair.quantity_per_hanger = norms
        await db.flush()
    return pairs, products


async def _import_pending_stock(
    db: AsyncSession,
    *,
    positions: Sequence[PlanPosition],
    actor: User,
) -> dict[str, int]:
    """Заводит остатки под незакрытые позиции ключом выдачи первой стадии.

    Позиция с невыдаваемым остатком — мёртвая строка плана: взять её в работу
    нечем, и демо-стенд на таком плане обрывается на первом же клике оператора.
    Поэтому для всех позиций, оставленных в состояниях ``draft``/``approved``,
    сид импортирует остаток доменным путём остатков — тем же, что и форма
    «Импорт остатков», а не прямыми проводками: остаток должен попасть и в
    проводки, и в историю импортов остатков.

    Ключ остатка — ровно тот, по которому выдача первой производственной
    стадии ищет материал (T-10):

    * секция — предшествующий склад маршрута: последний складской этап раньше
      первого производственного. После релиза его же выберет
      ``_find_preceding_stock_line``, но в момент пре-сида строк внутреннего
      плана у позиции ещё нет, поэтому склад берётся из этапов маршрута;
    * габарит — входной габарит позиции (``position_dimensions_for_task``),
      он же габарит заданий до трансформирующего этапа;
    * количество — входное (``input_quantity``, а не выходной ``quantity``):
      именно оно стоит в плане первой задачи (``raw_input_quantity_for``);
      у позиции без входа — её количество;
    * признак операций — операции этапов до первой производственной стадии
      включительно по предыдущему этапу, как вход этапа в подборе выдачи.
      У демо-маршрутов перед первой стадией только транзитный склад, поэтому
      это явный ``[]``: пустая ячейка импорта (``completed_operations_raw=""``)
      превращается импортом в ``[]``, а умолчание ``None`` — в «не
      зафиксировано», и такой остаток выдача не списывает.
    """
    if not positions:
        return {"items": 0, "imported": 0}

    route_ids = {position.route_id for position in positions if position.route_id is not None}
    stages_by_route: dict[int, list[RouteStage]] = {route_id: [] for route_id in route_ids}
    if route_ids:
        for stage in (
            await db.scalars(
                select(RouteStage)
                .where(RouteStage.route_id.in_(route_ids))
                .order_by(RouteStage.route_id, RouteStage.sequence)
            )
        ).all():
            stages_by_route[stage.route_id].append(stage)
    section_ids = {
        stage.effective_section_id
        for stages in stages_by_route.values()
        for stage in stages
        if stage.effective_section_id is not None
    }
    sections = (
        {
            section.id: section
            for section in (await db.scalars(select(Section).where(Section.id.in_(section_ids)))).all()
        }
        if section_ids
        else {}
    )

    items_by_section: dict[int, list[RemainderItem]] = {}
    for position in positions:
        if position.route_id is None:
            raise RuntimeError(
                f"{position.source_sku}: маршрут не назначен — пре-сиду незакрытой "
                "позиции некуда положить остаток"
            )
        stages = stages_by_route[position.route_id]
        first_production_index: int | None = None
        for index, stage in enumerate(stages):
            section = sections.get(stage.effective_section_id or -1)
            if section is not None and section.type == SECTION_TYPE_PRODUCTION:
                first_production_index = index
                break
        if first_production_index is None:
            raise RuntimeError(
                f"{position.source_sku}: в маршруте нет производственной стадии — "
                "пре-сиду незакрытой позиции некуда положить остаток"
            )
        source_section: Section | None = None
        for stage in reversed(stages[:first_production_index]):
            section = sections.get(stage.effective_section_id or -1)
            if section is not None and section.type in STOCK_TYPES:
                source_section = section
                break
        if source_section is None:
            raise RuntimeError(
                f"{position.source_sku}: перед первой производственной стадией нет "
                "склада-источника — пре-сиду незакрытой позиции некуда положить остаток"
            )
        previous_sequence = stages[first_production_index - 1].sequence if first_production_index else 0
        input_ops = await completed_operations_through_stage(
            db, route_id=position.route_id, through_sequence=previous_sequence
        )
        quantity = position.input_quantity if position.input_quantity is not None else position.quantity
        dimensions = position_dimensions_for_task(position)
        section_items = items_by_section.setdefault(source_section.id, [])
        section_items.append(
            RemainderItem(
                source_row_number=len(section_items) + 1,
                sku=position.source_sku,
                quantity=float(quantity),
                comment=f"{DEMO_PLAN_MARKER}: остаток под незакрытую позицию #{position.id}",
                product_id=position.product_id,
                product_name=position.source_name,
                status="valid",
                errors=[],
                raw_values=[],
                completed_operations_raw="" if not input_ops else None,
                completed_stages=[
                    {"operation_code": code, "operation_name": code} for code in input_ops
                ],
                dimensions=dimensions,
                dimensions_label=format_dimensions(dimensions),
            )
        )

    total_items = 0
    imported = 0
    for section_id, items in items_by_section.items():
        result = await apply_remainders_import(
            db,
            location_id=section_id,
            items=items,
            user=actor,
            skip_invalid=False,
            sheet_name=f"{DEMO_PLAN_MARKER}: остатки незакрытых позиций",
        )
        if not result.success:
            raise RuntimeError(
                f"Импорт остатков под незакрытые позиции не прошёл: {result.errors[:5]}"
            )
        total_items += len(items)
        imported += result.imported_count
    return {"items": total_items, "imported": imported}


def _daily_plan_specs(tasks: list[WorkTask], today: date) -> list[tuple[date, list[int]]]:
    """Разложить задания участка по истории дневных планов.

    Пересечение невозможно: ``daily_plan_items`` держит UNIQUE по
    ``work_task_id``, то есть задание принадлежит ровно одному дневному плану.
    Поэтому каждый план требует своей порции разных заданий, а не повторов.

    Два правила делают снимок «Обзора» осмысленным:

    * в карточке не меньше двух заданий, когда заданий хватает: план из одной
      позиции даёт 0 % или 100 %, а 100 % сразу закрывает план и убирает его
      из снимка;
    * выполненные задания раздаются «пирамидой»: первый круг — по одному в
      каждый план, следующие круги — только старым, поэтому у старых планов
      процент выше, у свежих ниже. Открытые задания добирают карточки
      поровну, чтобы ни один план не остался только из закрытых.

    Так задание в плане ведёт себя как в жизни: оно попадает туда открытым и
    закрывается позже, а снимок показывает и закрытые позиции открытых планов.
    Несколько планов на одну дату дают в UI номера №1 и №2, как в цехе.
    """
    if not tasks:
        return []
    total_plans = sum(_PLANS_PER_DAY)
    plan_count = min(total_plans, len(tasks))
    if len(tasks) >= 2:
        plan_count = min(plan_count, len(tasks) // 2)
    plan_slots = [offset for offset, per_day in enumerate(_PLANS_PER_DAY) for _ in range(per_day)]
    dates = [
        today - timedelta(days=len(_PLANS_PER_DAY) - 1 - offset)
        # Свежие даты приоритетнее: если заданий мало, история не должна
        # начинаться за девять дней до сегодня и обрываться в середине.
        for offset in plan_slots[-plan_count:]
    ]
    base, remainder = divmod(len(tasks), plan_count)
    sizes = [base + (1 if index < remainder else 0) for index in range(plan_count)]
    chunks: list[list[int]] = [[] for _ in range(plan_count)]
    capacity = list(sizes)

    def place(index: int, task: WorkTask) -> None:
        chunks[index].append(task.id)
        capacity[index] -= 1

    done = [task for task in tasks if task.status in RESOLVED_WORK_TASK_STATUSES]
    open_tasks = [
        task
        for task in tasks
        if task.status not in RESOLVED_WORK_TASK_STATUSES
        and task.status != WorkTaskStatus.cancelled
    ]

    # Пирамида: круг 0 — все планы, круг 1 — все кроме самого свежего, и так
    # далее. Старые планы участвуют в большем числе кругов и получают больше
    # закрытых заданий.
    cursor = 0
    for layer in range(plan_count):
        for index in range(plan_count - layer):
            if cursor >= len(done):
                break
            if capacity[index] <= 0:
                continue
            place(index, done[cursor])
            cursor += 1
        if cursor >= len(done):
            break
    # Закрытых заданий больше, чем даёт пирамида (очень большая история):
    # остаток кладём в свободные места от старых к свежим.
    for task in done[cursor:]:
        for index in range(plan_count):
            if capacity[index] > 0:
                place(index, task)
                break

    # Открытые задания: сначала по одному в каждый незаполненный план (со
    # свежих), затем остаток по кругу. План, целиком заполненный закрытыми,
    # остаётся закрытым и в снимок не попадает — это штатное поведение.
    cursor = 0
    for index in range(plan_count - 1, -1, -1):
        if cursor < len(open_tasks) and capacity[index] > 0:
            place(index, open_tasks[cursor])
            cursor += 1
    index = 0
    while cursor < len(open_tasks):
        if not any(capacity):
            break  # страховка от вечного цикла: все карточки уже заполнены
        if capacity[index] <= 0:
            index += 1
            if index == plan_count:
                index = 0
            continue
        place(index, open_tasks[cursor])
        cursor += 1
        index = (index + 1) % plan_count

    return [(date, chunk) for date, chunk in zip(dates, chunks, strict=True) if chunk]


def _progress_mode(index: int, total: int) -> str:
    """Раскладка позиций по бакетам прогресса (доли в ``_PROGRESS_BUCKETS``)."""
    ratio = index / total if total else 0.0
    edge = 0.0
    for name, share in _PROGRESS_BUCKETS:
        edge += share
        if ratio < edge:
            return name


#: Группы прогона с парным прогрессом: стороны фактической пары держат один
#: режим (``_pair_keys_for`` строит ключ пары, ``_pair_progress_modes``
#: распределяет по нему). Единственное место этого множества: его читают
#: построение плана (``_build_plan_demo`` — передавать ли ключи пар в прогон),
#: ключ пары (``_pair_keys_for`` — валидация группы) и тесты-дожиматели,
#: которым иначе пришлось бы держать дубль словаря парных групп.
PAIR_PROGRESS_GROUPS = frozenset({"anod", "pair"})


def _pair_progress_modes(pair_keys: Sequence[Hashable]) -> list[str]:
    """Режимы прогресса парной группы — по фактической паре, а не по индексу.

    Ключ пары задаёт вызывающий контекст (``_pair_keys_for``): строки одной
    пары несут одинаковый ключ, поэтому обе стороны держат один режим, а
    единицы нумеруются по порядку первого появления ключа в группе.
    Индекс единицы среди единиц группы идёт в те же бакеты, но
    ``_progress_mode(0, N)`` даёт ``done``, а пара в done не печатается:
    закрытая сторона даёт ``work_left=0`` на целевой стадии, и печатный лист
    пару не сводит. Поэтому для парных групп ``done`` явным правилом
    заменяется на ``partial``; глобальная ``_progress_mode`` для остальных
    групп не меняется.

    Группировка по индексу позиции (``index // 2``) здесь неверна: в срезе
    anod-группы порядок строк ``[ЮП-2974, ЮП-2256 спанбонд, ЮП-2256 стрейч]``
    стыковал чужую одиночную строку с чужой парой и разводил стороны пары
    по разным единицам.
    """
    unit_index_by_key: dict[Hashable, int] = {}
    unit_indexes: list[int] = []
    for key in pair_keys:
        if key not in unit_index_by_key:
            unit_index_by_key[key] = len(unit_index_by_key)
        unit_indexes.append(unit_index_by_key[key])
    unit_total = len(unit_index_by_key)
    modes: list[str] = []
    for unit_index in unit_indexes:
        mode = _progress_mode(unit_index, unit_total)
        modes.append("partial" if mode == "done" else mode)
    return modes


def _pair_keys_for(group_name: str, positions: Sequence[PlanPosition]) -> list[Hashable]:
    """Ключ фактической пары каждой позиции парной группы.

    ``anod``: пара — один SKU (две строки одного артикула в группе); одиночная
    строка без партнёра в наборе получает собственный ключ и потому свою
    единицу. ``pair``: пара — запись ``PAIR_NORMS``, содержащая SKU позиции
    (канонически упорядоченная пара артикулов); позиция без такой записи —
    одиночная единица по собственному индексу, чтобы не стыковать её с чужой
    парой. Партнёры по фикстуре идут соседями, но ключом является сама пара
    из ``PAIR_NORMS``, а не соседство позиций.
    """
    if group_name not in PAIR_PROGRESS_GROUPS:
        raise RuntimeError(f"Группа {group_name!r} не парная: ключ пары для неё не строится")
    if group_name == "anod":
        return [str(position.source_sku) for position in positions]
    # Осталась единственная группа из PAIR_PROGRESS_GROUPS — «pair».
    pair_by_sku: dict[str, tuple[str, str]] = {}
    for sku_a, sku_b, _length_m, _per_hanger in PAIR_NORMS:
        canonical = (sku_a, sku_b) if sku_a <= sku_b else (sku_b, sku_a)
        pair_by_sku[sku_a] = canonical
        pair_by_sku[sku_b] = canonical
    keys: list[Hashable] = []
    for index, position in enumerate(positions):
        pair = pair_by_sku.get(str(position.source_sku))
        keys.append(pair if pair is not None else ("single", index))
    return keys


def _whole_pieces(value: Decimal) -> Decimal:
    """Целые штуки из расчётной доли, округление по полу.

    Производство считает трубы и заготовки штуками, долей штуки не существует:
    дробь в ``complete``/``scrap`` уезжает в ledger, в остаток склада и в
    колонку «передать» (там она видна оператору как «619.2 шт»). По полу, а
    не по умолчанию: нельзя выпустить больше, чем реально выдано, иначе
    годные уедут за остаток выдачи.
    """
    return value.to_integral_value(rounding=ROUND_FLOOR)


async def _position_task_rows(
    db: AsyncSession, position_id: int
) -> list[tuple[WorkTask, SectionPlanLine, RouteStage, Section]]:
    """Все задания позиции по маршруту, в порядке стадий (только производственные)."""
    rows = (
        await db.execute(
            select(WorkTask, SectionPlanLine, RouteStage, Section)
            .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
            .join(RouteStage, RouteStage.id == WorkTask.route_stage_id)
            .join(Section, Section.id == WorkTask.section_id)
            .where(SectionPlanLine.plan_position_id == position_id, WorkTask.status != WorkTaskStatus.cancelled)
            .order_by(SectionPlanLine.sequence)
        )
    ).all()
    return [tuple(row) for row in rows]


async def _position_production_lines(
    db: AsyncSession, position_id: int
) -> list[tuple[SectionPlanLine, RouteStage, Section]]:
    """Строки плана позиции по производственным стадиям, в порядке маршрута.

    #555: строки плана есть на все этапы, а задания после трансформирующего
    этапа создаются по первому приходу материала. Демо-прогон идёт по строкам,
    а не по уже существующим заданиям, иначе глубокая цель (упаковка) выглядит
    отсутствующей в маршруте.
    """
    rows = (
        await db.execute(
            select(SectionPlanLine, RouteStage, Section)
            .join(RouteStage, RouteStage.id == SectionPlanLine.route_stage_id)
            .join(Section, Section.id == SectionPlanLine.section_id)
            .where(
                SectionPlanLine.plan_position_id == position_id,
                Section.type == SECTION_TYPE_PRODUCTION,
            )
            .order_by(SectionPlanLine.sequence)
        )
    ).all()
    return [tuple(row) for row in rows]


async def _ensure_tasks_through(
    db: AsyncSession,
    *,
    position: PlanPosition,
    lines: Sequence[tuple[SectionPlanLine, RouteStage, Section]],
) -> None:
    """Создать недостающие задания до целевой стадии демо-прогона (#555).

    Задание после трансформирующего этапа не предсоздаётся релизом. Демо
    моделирует приход материала: для каждой строки до целевой стадии задание
    создаётся здесь, с габаритом выхода предыдущей стадии. Дальше обычный
    ``_run_route_progress`` завершает порции и передаёт материал как оператор.
    Задания ЗА целевой стадией не создаются — иначе они остались бы
    ``waiting_previous`` без прихода (сироты T-28).
    """
    from app.services.route_transform import transform_fields_for_task

    tasks_by_line = {
        task.section_plan_line_id: task
        for task in (
            await db.scalars(
                select(WorkTask).where(
                    WorkTask.section_plan_line_id.in_([line.id for line, _stage, _section in lines])
                )
            )
        ).all()
    }
    previous: WorkTask | None = None
    for line, stage, _section in lines:
        task = tasks_by_line.get(line.id)
        if task is None:
            dimensions = None
            if previous is not None:
                outgoing = (previous.outputs or [None])[0]
                dimensions = (
                    (outgoing or {}).get("dimensions") if outgoing is not None else None
                ) or previous.dimensions
            transform_fields = {}
            if stage.transforms_dimensions:
                transform_fields = await transform_fields_for_task(
                    db,
                    route_stage_id=line.route_stage_id,
                    plan_position_id=line.plan_position_id,
                    task_quantity=line.planned_quantity,
                )
            task = WorkTask(
                section_plan_line_id=line.id,
                section_id=line.section_id,
                product_id=line.product_id,
                route_stage_id=line.route_stage_id,
                planned_quantity=line.planned_quantity,
                status=WorkTaskStatus.waiting_previous,
                due_date=line.due_date,
                dimensions=dimensions,
                **transform_fields,
            )
            db.add(task)
            await db.flush()
        previous = task



async def _ensure_source_stock(
    db: AsyncSession, line: SectionPlanLine, task: WorkTask, actor_id: int, action_id: int
) -> bool:
    """Заложить сырьё на склад перед первой производственной стадией позиции.

    Склад ищется той же функцией, что и в выдаче, иначе остаток уедет на
    участок, а выдача упадёт «недостаточно сырья». Габарит обязан совпадать с
    габаритом задания: StockLedger ищет баланс по точному JSON-ключу.

    Признак «пройденные операции» (ADR-0055) — та же ось, только точная:
    демо-сырьё закладывается в ту же ops-группу, из которой его потом
    заберёт ``transfer_send`` с фейкового складского задания (write-off
    по признаку СПГ, а не «хоть с какой строки»). Признак берётся из
    маршрута складской строки до её этапа включительно — ровно то, что
    выведет ``record()`` для TRANSFER_SEND этого задания. Остаток читается
    по полному ключу баланса (габарит × признак операций × GOOD), иначе
    ``db.scalar`` поднял бы ``MultipleResultsFound`` на артикуле, у
    которого на участке лежит и сырьё, и подготовленное.
    """
    source = await _find_preceding_stock_line(
        db, plan_position_id=line.plan_position_id, before_sequence=line.sequence
    )
    if source is None:
        return False
    stock_line, stock_section = source
    dimensions = task.dimensions
    stock_stage = await db.get(RouteStage, stock_line.route_stage_id)
    stock_ops = (
        await completed_operations_through_stage(
            db,
            route_id=stock_line.route_id,
            through_sequence=stock_stage.sequence if stock_stage else 0,
        )
        if stock_stage is not None
        else None
    )
    balance = await db.scalar(
        select(func.coalesce(func.sum(StockBalance.balance_qty), 0)).where(
            StockBalance.product_id == task.product_id,
            StockBalance.location_id == stock_section.id,
            StockBalance.quality_state == QualityState.GOOD,
            dimensions_match_clause(StockBalance.dimensions, dimensions),
            completed_operations_match_clause(StockBalance.completed_operations, stock_ops),
        )
    )
    balance = Decimal(balance or 0)
    if balance >= task.planned_quantity:
        return False
    await StockCommandService().record(
        db,
        StockCommand(
            product_id=task.product_id,
            quantity=task.planned_quantity - balance,
            reason=Reason.MANUAL_IN,
            to_location_id=stock_section.id,
            quality_state=QualityState.GOOD,
            created_by=actor_id,
            comment="Демо-сырьё под план",
            dimensions=dimensions,
            # Вне плана ``record()`` признак не выводит — задаём явно, иначе
            # демо-сырьё легло бы в NULL-группу и выдача его не нашла бы.
            completed_operations=stock_ops,
            action_id=action_id,
        ),
    )
    return True


def _target_section_for(
    index: int,
    target_order: list[int],
    route_section_ids: set[int],
) -> int | None:
    """Демо-участок, на котором останавливается прогон позиции.

    Позиции делятся между участками по кругу, но маршрут решает: спанбонд
    («П/ф») не заходит на пилу и упаковку, и назначать ему такой участок
    нельзя — иначе позиция осталась бы недоигранной. Берём первый участок
    круга, который есть в маршруте позиции. ``index`` — порядковый номер
    позиции, ``target_order`` — участки демо по кругу.
    """
    for offset in range(len(target_order)):
        candidate = target_order[(index + offset) % len(target_order)]
        if candidate in route_section_ids:
            return candidate
    return None


async def _run_route_progress(
    db: AsyncSession,
    positions: list[PlanPosition],
    target_order: list[int],
    actor_id: int,
    scrap_policy,
    start: datetime,
    pair_keys: Sequence[Hashable] | None = None,
) -> dict[str, object]:
    """Прогнать позиции по маршруту до назначенного участка.

    Позиции делятся между участками своей группы (``target_order``): у каждого
    своя глубина прогона, так что задания есть и в работе, и в ожидании. Стадии
    до целевой проходятся целиком — иначе задания целевого участка остались бы
    ``waiting_previous`` и не попали бы в доску под фильтром «Активные».
    """
    stats: dict[str, object] = {"stages": 0, "completed": 0, "partial": 0, "issued": 0, "skipped": []}
    action = await action_journal_service.log(db, action_type="seed_demo_packing_plan")
    total = len(positions)
    if pair_keys is not None and len(pair_keys) != total:
        raise RuntimeError(
            f"Ключей пар {len(pair_keys)} на {total} позиций: режим пары не определён"
        )
    pair_modes = _pair_progress_modes(pair_keys) if pair_keys is not None else None
    for index, position in enumerate(positions):
        lines = await _position_production_lines(db, position.id)
        target_section_id = _target_section_for(
            index, target_order, {section.id for _line, _stage, section in lines}
        )
        if target_section_id is None:
            stats["skipped"].append(f"{position.source_sku}#pos{position.id}: нет демо-участка в маршруте")
            continue
        stop_line_index = next(
            (i for i, (_line, _stage, section) in enumerate(lines) if section.id == target_section_id),
            None,
        )
        if stop_line_index is None:
            stats["skipped"].append(f"{position.source_sku}#pos{position.id}: цель вне маршрута")
            continue
        # #555: задания после трансформирующего этапа создаются по приходу.
        # Демо моделирует приход до целевой стадии, поэтому недостающие задания
        # заводятся здесь; за целью не создаём — это были бы сироты T-28.
        await _ensure_tasks_through(
            db, position=position, lines=lines[: stop_line_index + 1]
        )
        rows = await _position_task_rows(db, position.id)
        stop_index = next((i for i, row in enumerate(rows) if row[3].id == target_section_id), None)
        mode = pair_modes[index] if pair_modes is not None else _progress_mode(index, total)
        try:
            carry: Decimal | None = None
            for stage_index, (task, line, stage, _section) in enumerate(rows[: stop_index + 1]):
                performed_at = start + timedelta(minutes=index * 15 + stage_index * 3)
                accounted_at = performed_at + timedelta(minutes=1)
                key = f"{DEMO_PLAN_MARKER.lower()}:pos{position.id}:stage{stage.sequence}"
                # Объём выдачи берётся из факта предыдущей стадии: план по нормам
                # может требовать больше, чем реально прошло, и выдача «впрок»
                # упала бы на отрицательном остатке участка-источника.
                quantity = task.planned_quantity if carry is None else min(carry, task.planned_quantity)
                if stage_index == 0:
                    await _ensure_source_stock(db, line, task, actor_id, action.id)
                    await _ensure_task_issued_via_transfer(
                        db,
                        task=task,
                        line=line,
                        quantity=quantity,
                        prev_task=None,
                        actor_id=actor_id,
                        comment="Демо-выдача упаковочного плана",
                        source_ref=DEMO_PLAN_MARKER,
                        operation_key=key,
                        executor_user_id=actor_id,
                        performed_at=performed_at,
                        accounted_at=accounted_at,
                    )
                    stats["stages"] += 1
                # Для последующих стадий выдача уже выполнена в конце
                # предыдущей итерации — вместе с габаритом выхода. Повторный
                # вызов искал бы остаток по входному размеру и падал на
                # позициях с раскроем.
                if stage_index < stop_index:
                    # Промежуточные стадии проходятся без брака намеренно: брак
                    # уменьшает передачу, а статус ``completed`` требует
                    # transferred >= planned. С копеечным браком задание зависало
                    # в ``in_progress`` с полным визуалом «всё сделано» и плитка
                    # участка врала («в работе 38» при нулевой очереди). Возврат
                    # невыбранного в запас — отдельная доменная операция, а не
                    # побочка демо-прогона. Брак остаётся на упаковке, где он
                    # виден в колонках и означает «в работе».
                    good = quantity
                    await complete_task(
                        db,
                        task_id=task.id,
                        good_quantity=good,
                        defect_quantity=Decimal(0),
                        actor_id=actor_id,
                        defect_reason="demo_defect",
                        comment="Демо-выполнение упаковочного плана",
                        idempotency_key=f"{key}:complete",
                        executor_user_id=actor_id,
                        performed_at=performed_at,
                        accounted_at=accounted_at,
                        scrap_policy=scrap_policy,
                    )
                    if stage_index + 1 <= stop_index:
                        # Трансформирующая стадия (пила) с раскроем отдаёт дальше
                        # выходы, а не вход: габарит и количество берутся из
                        # ``outputs``, иначе бюджет передачи считается по
                        # несуществующему размеру и отправка отклоняется.
                        outgoing = (task.outputs or [{}])[0]
                        next_task = rows[stage_index + 1][0]
                        # Отправлять надо фактически произведённое: у стадии с
                        # раскроем выход считается пропорционально нетто-входу,
                        # поэтому заявленный объём на копейку больше и отправка
                        # упирается в бюджет передачи.
                        produced = (
                            await StockProjectionManager().get_task_cache(db, task.id)
                        )["completed_quantity"]
                        carry = min(produced, next_task.planned_quantity)
                        await transfer_send(
                            db,
                            from_task_id=task.id,
                            to_task_id=next_task.id,
                            quantity=carry,
                            dimensions=outgoing.get("dimensions") or task.dimensions,
                            actor_id=actor_id,
                            comment="Демо-передача по маршруту",
                            idempotency_key=f"{key}:send",
                            executor_user_id=actor_id,
                            performed_at=performed_at,
                            accounted_at=accounted_at,
                        )
                    continue
                if mode == "issued":
                    stats["issued"] += 1
                    continue
                # Штук у нас не бывает: годные и брак — целые. Доля от плана
                # округляется по полу (не выдаём больше выпущенного) и не в
                # ноль — нулевая порция не проходит `complete_task`. Иначе
                # 0.6·1032 = 619.2 уезжает в ledger, в остаток склада и в
                # колонку «передать» готовой продукции.
                issued = Decimal(
                    str((await StockProjectionManager().get_task_cache(db, task.id))["issued_quantity"])
                )
                share = Decimal(1) if mode == "done" else Decimal("0.6")
                good = min(_whole_pieces(issued * share), _whole_pieces(issued))
                # На позициях с раскроем материал приходит на участок с
                # габаритом выхода (например 0,9 м), а задание остаётся с
                # входным (2,7 м): брак списывается по габариту задания, и на
                # таком размере остатка нет — проводка падала бы с «недостаточно
                # сырья». Там брак не закладываем.
                split_arrival = any(
                    (group.get("dimensions") or {}) != (task.dimensions or {})
                    for group in (rows[stop_index - 1][0].outputs if stop_index else [])
                )
                # Брак ~1 % выданного, но не меньше штуки: он виден в колонках
                # доски и означает «в работе». Больше остатка годных — нельзя.
                # Но только на последней производственной стадии: если после
                # стоп-стадии есть следующая производственная задача, брак
                # урезает good, а она закрывается по processed-входу и уже
                # никогда не доберёт свой план (T-12: пила недополучала 1–4 шт).
                has_downstream_production = any(
                    downstream_section.type == SECTION_TYPE_PRODUCTION
                    for _task, _line, _stage, downstream_section in rows[stop_index + 1 :]
                )
                defect = (
                    Decimal(0)
                    if split_arrival or has_downstream_production
                    else min(
                        _whole_pieces(issued - good),
                        max(_whole_pieces(issued * Decimal("0.01")), Decimal(1)),
                    )
                )
                await complete_task(
                    db,
                    task_id=task.id,
                    good_quantity=good,
                    defect_quantity=defect,
                    actor_id=actor_id,
                    defect_reason="demo_defect",
                    comment="Демо-выполнение упаковки",
                    idempotency_key=f"{key}:complete",
                    executor_user_id=actor_id,
                    performed_at=performed_at,
                    accounted_at=accounted_at,
                    scrap_policy=scrap_policy,
                )
                stats["completed" if mode == "done" else "partial"] += 1
        except ValueError as exc:
            stats["skipped"].append(f"{position.source_sku}#pos{position.id}: {exc}")
    return stats


def _merge_route_progress(*parts: dict[str, object]) -> dict[str, object]:
    """Свести отчёты прогонов по группам позиций в один.

    Прогон идёт двумя вызовами (базовые строки и строки подготовки), но
    потребителю счётчики нужны общие: сколько стадий закрыто, что «в работе», а
    что выдано. Списки ``skipped`` склеиваются — молча терять пропущенную
    позицию нельзя.
    """
    merged: dict[str, object] = {
        "stages": 0,
        "completed": 0,
        "partial": 0,
        "issued": 0,
        "skipped": [],
    }
    for part in parts:
        for key in ("stages", "completed", "partial", "issued"):
            merged[key] = int(merged[key]) + int(part.get(key) or 0)
        merged["skipped"] = list(merged["skipped"]) + list(part.get("skipped") or [])
    return merged


@dataclass(slots=True)
class _PlanDemo:
    """Собранный план демо: позиции по группам прогона и по состоянию строк."""

    plan_id: int
    positions: list[PlanPosition]
    by_status: dict[str, list[PlanPosition]]
    groups: dict[str, list[PlanPosition]]


async def _import_plan_demo(
    db: AsyncSession,
    *,
    filename: str,
    content: bytes,
    column_mapping: Mapping[str, object] | None,
    profile_id: int,
    actor: User,
    normalize_hanger_quantity: bool = True,
) -> int:
    """Импортировать лист в НОВЫЙ план и применить change set.

    ``production_plan_id=None`` вместе с ``mode=create_plan`` — единственный
    способ получить отдельный план на каждый набор строк: импорт сам создаёт
    план и никогда не сливает лист в чужой.
    """
    result = await create_excel_import_change_set(
        db,
        filename=filename,
        content=content,
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        sheet_index=0,
        mode=ImportBatchMode.create_plan,
        production_plan_id=None,
        column_mapping=dict(column_mapping) if column_mapping else None,
        rule_profile_id=profile_id,
        normalize_hanger_quantity=normalize_hanger_quantity,
        user=actor,
    )
    await apply_change_set(db, int(result["change_set_id"]))
    return int(result["production_plan_id"])


def _fold_row_groups(rows: Sequence[Mapping[str, object]]) -> list[list[Mapping[str, object]]]:
    """Свернуть строки листа в группы — так же, как это делает импорт (ADR-0003).

    Единица импорта — группа строк с объединённой ячейкой входа, а не строка:
    открывающая строка задаёт вход, а каждая следующая без своего входного
    количества становится ещё одним выходом той же позиции. Признак
    продолжения — ``input_continuation`` в строке фикстуры; именно по нему лист
    остаётся без входного количества в этой строке.

    Группы идут в порядке строк, поэтому ``zip(groups, positions)`` сопоставляет
    их с позициями импорта один в один.
    """
    groups: list[list[Mapping[str, object]]] = []
    for row in rows:
        if row.get("input_continuation") and groups:
            groups[-1].append(row)
        else:
            groups.append([row])
    return groups


async def _build_plan_demo(
    db: AsyncSession,
    *,
    plan_rows: Sequence[Mapping[str, object]],
    group_of_row: Callable[[Mapping[str, object]], str],
    filename: str,
    content: bytes,
    column_mapping: Mapping[str, object] | None,
    profile_id: int,
    actor: User,
    sections: Mapping[str, Section],
    run_route: bool,
    start: datetime,
    scrap_policy,
    normalize_hanger_quantity: bool = True,
) -> _PlanDemo:
    """Собрать один план демо целиком: импорт → состояния → релиз → маршрут.

    Единица сопоставления — позиция, и она соответствует **группе** строк
    листа, а не строке (ADR-0003): строки с объединённым входом импортируются
    одной позицией с несколькими выходами. Поэтому строки свёрнуты в группы
    тем же признаком, по которому лист их собирает, — ``input_continuation``.
    Состояние и группа прогона берутся у открывающей строки группы. Расхождение
    числа позиций с числом групп означало бы, что импорт склеил или потерял
    строки, и продолжать нельзя.
    """
    row_groups = _fold_row_groups(plan_rows)
    plan_id = await _import_plan_demo(
        db,
        filename=filename,
        content=content,
        column_mapping=column_mapping,
        profile_id=profile_id,
        actor=actor,
        normalize_hanger_quantity=normalize_hanger_quantity,
    )
    positions = list(
        (
            await db.scalars(
                select(PlanPosition)
                .where(
                    PlanPosition.production_plan_id == plan_id,
                    PlanPosition.status != PlanPositionStatus.cancelled,
                )
                .order_by(PlanPosition.id)
            )
        ).all()
    )
    if not positions:
        raise RuntimeError(f"Импорт {filename} не создал ни одной позиции")
    if len(positions) != len(row_groups):
        raise RuntimeError(
            f"Импорт {filename} создал {len(positions)} позиций на {len(row_groups)} групп "
            f"строк листа ({len(plan_rows)} строк): строки склеились или потерялись, "
            "состояния и группы разъедутся"
        )
    invalid = [
        (item.source_sku, item.source_row_number, item.validation_errors)
        for item in positions
        if item.validation_errors
    ]
    if invalid:
        raise RuntimeError(f"Позиции не прошли валидацию: {invalid[:5]}")

    # Состояние и группа прогона — по открывающей строке: продолжение группы
    # отдельной операцией не является (ADR-0003).
    lifecycles = [_lifecycle_of(group[0]) for group in row_groups]
    by_status: dict[str, list[PlanPosition]] = {name: [] for name in LIFECYCLES}
    groups: dict[str, list[PlanPosition]] = {}
    for group, position, state in zip(row_groups, positions, lifecycles, strict=True):
        by_status[state].append(position)
        # Задание есть только у выпущенной позиции, поэтому в группах
        # прогона (а через них — в дневных планах) остаются выпущенные.
        if state == LIFECYCLE_RELEASED:
            groups.setdefault(group_of_row(group[0]), []).append(position)

    # Своя норма подвеса — до утверждения и релиза, как её ставит планировщик
    # на экране «План» (там её и разрешено менять: у выпущенной позиции поле
    # закрыто). Дальше строка едет по маршруту уже со своей нормой, а не с
    # парной.
    for group, position in zip(row_groups, positions, strict=True):
        row = group[0]
        own_norm = row.get("own_norm")
        if own_norm is None:
            continue
        if int(own_norm) <= 0:
            raise RuntimeError(f"{position.source_sku}: неположительная своя норма {own_norm!r}")
        payload = dict(position.source_payload or {})
        payload["quantity_per_hanger"] = int(own_norm)
        # Своя норма делает позицию одиночной: снапшот пары, который импорт
        # успел записать по соседним строкам, помечаем неактуальным (T-17).
        # Иначе payload утверждает одновременно «пара resolved, N=30» и
        # собственный override, и корректность держится только на приоритете
        # резолверов (backend и фронт берут override первее снапшота).
        pair_marker = payload.get("product_pair")
        if isinstance(pair_marker, dict) and pair_marker.get("resolved") is True:
            payload["product_pair"] = {
                **pair_marker,
                "resolved": False,
                "reason": "override_own_norm",
                "quantity_per_hanger": None,
                "source": None,
            }
        # Присваивание, а не мутация: JSONB in-place правки не видит.
        position.source_payload = payload

    for position, state in zip(positions, lifecycles, strict=True):
        # Неутверждённые строки сид оставляет в ``draft`` — ровно то состояние,
        # в котором позиция ждёт решения планировщика.
        if state == LIFECYCLE_DRAFT:
            continue
        await approve_plan_position(
            db,
            position.production_plan_id,
            position.id,
            force=True,
            reason=f"{DEMO_PLAN_MARKER}: демо-стенд наполняется принудительным утверждением",
        )

    # Утверждённые без релиза позиции в батч не входят: у них не будет ни
    # ``SectionPlanLine``, ни задания — это и есть «утверждено, но не взято в
    # работу».
    releasable = [
        {"plan_position_id": position.id, "release_quantity": str(position.quantity)}
        for position, state in zip(positions, lifecycles, strict=True)
        if state == LIFECYCLE_RELEASED
    ]
    batch = await create_release_batch(
        db,
        production_plan_id=plan_id,
        positions=releasable,
        batch_type=ReleaseBatchType.manual,
        name=_demo_batch_name(filename),
    )
    await release_batch(db, int(batch["id"]))
    await db.flush()

    if run_route:
        for group_name, group_positions in groups.items():
            if not group_positions:
                continue
            _ROUTE_PROGRESS_PARTS.append(
                await _run_route_progress(
                    db,
                    positions=group_positions,
                    target_order=[
                        sections[code].id for code in _GROUP_TARGET_SECTIONS[group_name]
                    ],
                    actor_id=actor.id,
                    scrap_policy=scrap_policy,
                    start=start,
                    # Парные группы распределяют прогресс по фактическому
                    # ключу пары, который строит вызывающий контекст (T-14 —
                    # товарные пары из PAIR_NORMS, T-14b — SKU anod-пар):
                    # стороны пары не должны разъезжаться по бакетам, иначе
                    # done-сторона даёт work_left=0 на ANODIZING и печатный
                    # лист не сводит.
                    pair_keys=(
                        _pair_keys_for(group_name, group_positions)
                        if group_name in PAIR_PROGRESS_GROUPS
                        else None
                    ),
                )
            )
    return _PlanDemo(
        plan_id=plan_id,
        positions=positions,
        by_status=by_status,
        groups=groups,
    )


#: Отчёты прогонов маршрута текущего прогона сида. Список модульный, потому
#: что отчёты собирают планы по очереди, а потребителю нужен один счётчик
#: (``_merge_route_progress``). Сид однопоточный и параллельных прогонов не
#: бывает: список очищается на входе ``seed_packing_plan_demo``.
_ROUTE_PROGRESS_PARTS: list[dict[str, object]] = []


async def _existing_demo_seed_marker(db: AsyncSession) -> bool:
    """Есть ли на БД уже загруженное этим сидером демо (T-11).

    Признак — не имя плана (импорт именует его «Import …» по листу) и не дата
    в имени файла, а два префикса, которые пишет сам сидер: имя release-batch
    в ``_build_plan_demo`` (строит ``_demo_batch_name``) и имя import-файла в
    ``seed_packing_plan_demo`` (строит ``_demo_filename``). Проверка читает те
    же константы префиксов (``_DEMO_BATCH_PREFIX`` / ``_DEMO_FILE_PREFIX``),
    из которых строятся имена, — переименование шаблона не может молча
    отключить guard. Дата — суффикс после префикса и в проверку не входит.
    """
    demo_batch = await db.scalar(
        select(ReleaseBatch.id).where(ReleaseBatch.name.startswith(_DEMO_BATCH_PREFIX)).limit(1)
    )
    if demo_batch is not None:
        return True
    demo_file = await db.scalar(
        select(ImportFile.id)
        .where(ImportFile.original_filename.startswith(_DEMO_FILE_PREFIX))
        .limit(1)
    )
    return demo_file is not None


async def seed_packing_plan_demo(
    db: AsyncSession,
    *,
    reset: bool = True,
    run_route: bool = True,
    rows: Iterable[Mapping[str, object]] | None = None,
    prep_stage_rows: Iterable[Mapping[str, object]] | None = None,
    lamination_rows: Iterable[Mapping[str, object]] | None = None,
    finished_stock_rows: Iterable[Mapping[str, object]] | None = None,
) -> dict:
    """Наполнить «Участки» тремя планами: упаковочным, подготовительным и ламинации.

    ``reset=True`` сносит всю оперативку (как ``db:seed --force``) и собирает
    демо-набор заново, поэтому результат детерминирован и повторяем.

    ``reset=False`` (CLI ``--keep``) — только первый сид на БД, где демо ещё
    нет: если демо уже загружено (см. ``_existing_demo_seed_marker``), сид
    громко отказывается до любых записей, иначе повторный запуск задвоил бы
    планы, позиции, задания, дневные планы и остатки (B6/T-11). Пересборка
    демо — повторным запуском без ``--keep``.

    Плана три, и у каждого свой шаблон импорта:

    * упаковочный — «Упаковочная карта РП» (``DEMO_PLAN_ROWS``), маршрут до
      отгрузки, все шесть участков демо;
    * подготовительный — «План подготовительного участка» (#313,
      ``PREP_STAGE_PLAN_ROWS``), маршрут ``RAW_STOCK`` → участки подготовки →
      ``PREP_STOCK``;
    * ламинации — «План ламинации» (#491, ``LAMINATION_PLAN_ROWS``), маршрут
      ``RAW_STOCK`` → ``LAMINATION`` → ``DRILLING`` → ``SAWING`` → ``PACKING``
      → склады. Для него сид сначала кладёт сырьё на ``RAW_STOCK`` (импорт
      остатков), и уже из этого остатка маршрут забирает материал.

    ``rows``, ``prep_stage_rows`` и ``lamination_rows`` — строки листов
    соответствующих планов; по умолчанию вся фикстура. Тесты передают срезы,
    чтобы прогнать доменный путь целиком (импорт → approve → release →
    маршрут → задания → дневные планы) на десятке строк вместо всего датасета.
    Строка вне блоков фикстуры — ошибка: её позиция не попадёт ни в одну
    группу (``_row_group``).

    Состояние позиции задаёт сама строка (ключ ``lifecycle``): ``draft`` — не
    утверждена, ``approved`` — утверждена без релиза, ``released`` — ушла в
    работу. Без первых двух демо показывало бы только «всё в работе».

    Прод-окружение запрещено: сид сносит планы, задания и проводки, а на проде
    они живые. Проверка — на входе, до любой записи (канон ``routes_seed``:
    ``settings.ENV in ("prod", "production")``).
    """
    if settings.ENV.strip().lower() in PROD_ENVS:
        raise RuntimeError(
            f"Демо-сид упаковочного плана запрещён в окружении {settings.ENV}: он сносит "
            "производственные планы, задания и проводки. Запускать только в dev/test."
        )
    plan_rows: tuple[Mapping[str, object], ...] = (
        DEMO_PLAN_ROWS if rows is None else tuple(rows)
    )
    stage_rows: tuple[Mapping[str, object], ...] = (
        PREP_STAGE_PLAN_ROWS if prep_stage_rows is None else tuple(prep_stage_rows)
    )
    lam_rows: tuple[Mapping[str, object], ...] = (
        LAMINATION_PLAN_ROWS if lamination_rows is None else tuple(lamination_rows)
    )
    # #554: четвёртый план — часть полного демо. Срез фикстуры его не получает,
    # если строки не переданы явно: тесты среза держат ровно два плана.
    if finished_stock_rows is not None:
        fs_rows: tuple[Mapping[str, object], ...] = tuple(finished_stock_rows)
    else:
        fs_rows = FINISHED_STOCK_PLAN_ROWS if rows is None else ()
    if not plan_rows and not stage_rows and not lam_rows and not fs_rows:
        raise RuntimeError("Список строк демо-плана пуст")
    if not reset and await _existing_demo_seed_marker(db):
        raise RuntimeError(
            "Демо «Участков» уже загружено на этой БД: повторный запуск с ключом --keep "
            "задвоил бы планы, позиции, задания, дневные планы и остатки. "
            "Перезапустите сид без ключа --keep, чтобы пересобрать демо с нуля."
        )
    _ROUTE_PROGRESS_PARTS.clear()
    stats: dict[str, object] = {}
    if reset:
        stats["cleared_rows"] = sum((await clear_generated_production_data(db)).values())
        # clear_generated_production_data не трогает дневные планы, а их состав
        # ссылается на work_tasks каскадом — без сноса повторный прогон падал бы
        # на UNIQUE(work_task_id).
        stats["cleared_daily_plans"] = (await db.execute(delete(DailyPlan))).rowcount or 0

    actor = await db.scalar(select(User).order_by(User.id).limit(1))
    if actor is None:
        raise RuntimeError("Нет пользователей — выполните `npm run db:seed`")
    sections = {
        code: await db.scalar(select(Section).where(Section.code == code))
        for code in (*DEMO_SECTION_CODES, DEMO_LAMINATION_SECTION_CODE, RAW_STOCK_SECTION_CODE)
    }
    missing = [code for code, section in sections.items() if section is None]
    if missing:
        raise RuntimeError(f"Справочник участков не засеян ({missing}) — выполните `npm run db:seed`")

    stats["products"] = 0
    stats["lengths"] = 0
    stats["processed_flags"] = 0
    if plan_rows:
        plan_stats = await _ensure_products(db, plan_rows)
        stats["products"] += plan_stats["products"]
        stats["lengths"] += plan_stats["lengths"]
        # Пары заводятся всегда, даже если срез фикстуры строк пары не содержит:
        # демо-справочник пар должен быть одинаковым при любом срезе.
        pairs, pair_products = await _ensure_product_pairs(db)
        stats["product_pairs"] = pairs
        stats["products"] += pair_products
    if stage_rows:
        stage_stats = await _ensure_prep_stage_products(db, stage_rows)
        stats["products"] += stage_stats["products"]
        stats["lengths"] += stage_stats["lengths"]
    if lam_rows:
        lam_stats = await _ensure_lamination_products(db, lam_rows)
        stats["products"] += lam_stats["products"]
        stats["lengths"] += lam_stats["lengths"]
        stats["processed_flags"] += lam_stats["flags"]
    if fs_rows:
        fs_stats = await _ensure_products(db, fs_rows)
        stats["products"] += fs_stats["products"]
        stats["lengths"] += fs_stats["lengths"]

    # Профили правил обязательны: без них импорт раскладывает все позиции на
    # шаблонный маршрут, где операции — заглушки без кодов, и доска участка
    # показывает вместо цвета и упаковки позиции пустую операцию.
    profiles = {
        code: await db.scalar(select(RouteRuleProfile).where(RouteRuleProfile.code == code))
        for code in (
            DEMO_ROUTE_PROFILE_CODE,
            DEMO_PREP_STAGE_PROFILE_CODE,
            DEMO_LAMINATION_PROFILE_CODE,
            DEMO_FINISHED_STOCK_PROFILE_CODE,
        )
    }
    missing_profiles = [code for code, profile in profiles.items() if profile is None]
    if missing_profiles:
        raise RuntimeError(
            f"Профили маршрута не засеяны ({missing_profiles}) — выполните `npm run db:seed`"
        )

    # Дата в имени файла — человекочитаемая метка локального дня снятия демо,
    # а не инстант: в проде контейнер UTC, а смена шкалы развела бы имя файла и
    # остальные демо-метки.
    day = date.today().isoformat()  # noqa: DTZ011 — метка, не инстант
    # Демо-время операций: 08:00 UTC текущего дня. Дату берём в UTC, а не
    # `date.today()`: смешение локальной даты с `tzinfo=UTC` давало 08:00 UTC
    # «вчерашней» даты на хостах восточнее UTC.
    progress_start = datetime.now(UTC).replace(hour=8, minute=0, second=0, microsecond=0)
    scrap_policy = build_plant_config().production.scrap_policy

    # Пред-сид сырья идёт ДО сборки плана ламинации: маршрут должен забирать
    # материал из уже лежащего остатка, а не из воздуха. Импорт остатков
    # коммитит сессию сам — это осознанно неатомарный демо-файл остатков.
    if lam_rows:
        stats["lamination_raw_stock"] = await _preseed_lamination_stock(
            db,
            rows=lam_rows,
            section=sections[RAW_STOCK_SECTION_CODE],
            actor=actor,
        )

    plans: list[_PlanDemo] = []
    if plan_rows:
        plans.append(
            await _build_plan_demo(
                db,
                plan_rows=plan_rows,
                group_of_row=_row_group,
                filename=_demo_filename("packing-plan", day),
                content=_plan_workbook(plan_rows),
                column_mapping=None,
                profile_id=profiles[DEMO_ROUTE_PROFILE_CODE].id,
                actor=actor,
                sections=sections,
                run_route=run_route,
                start=progress_start,
                scrap_policy=scrap_policy,
            )
        )
    if fs_rows:
        fs_template = await db.scalar(
            select(ImportTemplate).where(
                ImportTemplate.code == DEMO_FINISHED_STOCK_TEMPLATE_CODE
            )
        )
        if fs_template is None or not fs_template.column_mapping:
            raise RuntimeError(
                f"Шаблон импорта «{DEMO_FINISHED_STOCK_TEMPLATE_CODE}» не засеян или пуст — "
                "выполните `npm run db:seed`"
            )
        plans.append(
            await _build_plan_demo(
                db,
                plan_rows=fs_rows,
                group_of_row=lambda _row: "finished_stock",
                filename=_demo_filename("finished-stock-plan", day),
                content=_plan_workbook(fs_rows),
                column_mapping=fs_template.column_mapping,
                profile_id=profiles[DEMO_FINISHED_STOCK_PROFILE_CODE].id,
                actor=actor,
                sections=sections,
                run_route=run_route,
                start=progress_start,
                scrap_policy=scrap_policy,
            )
        )
    if stage_rows:
        # У профиля ``prep_stage_plan`` нет связи с шаблоном импорта, поэтому
        # маппинг колонок передаём явно: заголовки «Операция»/«Кол-во, шт» не
        # разбираются дефолтными синонимами. Берём его из строки ``import_templates``,
        # а не из сид-константы — демо должно работать ровно с тем, что создал
        # ``npm run db:seed``, иначе расхождение справочника останется незамеченным.
        template = await db.scalar(
            select(ImportTemplate).where(ImportTemplate.code == DEMO_PREP_STAGE_TEMPLATE_CODE)
        )
        if template is None or not template.column_mapping:
            raise RuntimeError(
                f"Шаблон импорта «{DEMO_PREP_STAGE_TEMPLATE_CODE}» не засеян или пуст — "
                "выполните `npm run db:seed`"
            )
        plans.append(
            await _build_plan_demo(
                db,
                plan_rows=stage_rows,
                group_of_row=lambda _row: "prep_stage",
                filename=_demo_filename("prep-stage-plan", day),
                content=_prep_stage_workbook(stage_rows),
                column_mapping=template.column_mapping,
                profile_id=profiles[DEMO_PREP_STAGE_PROFILE_CODE].id,
                actor=actor,
                sections=sections,
                run_route=run_route,
                start=progress_start,
                scrap_policy=scrap_policy,
            )
        )
    if lam_rows:
        lamination_template = await db.scalar(
            select(ImportTemplate).where(ImportTemplate.code == DEMO_LAMINATION_TEMPLATE_CODE)
        )
        if lamination_template is None or not lamination_template.column_mapping:
            raise RuntimeError(
                f"Шаблон импорта «{DEMO_LAMINATION_TEMPLATE_CODE}» не засеян или пуст — "
                "выполните `npm run db:seed`"
            )
        plans.append(
            await _build_plan_demo(
                db,
                plan_rows=lam_rows,
                group_of_row=_row_group,
                filename=_demo_filename("lamination-plan", day),
                content=_plan_workbook(lam_rows),
                column_mapping=lamination_template.column_mapping,
                profile_id=profiles[DEMO_LAMINATION_PROFILE_CODE].id,
                actor=actor,
                sections=sections,
                run_route=run_route,
                start=progress_start,
                scrap_policy=scrap_policy,
                # Подвесов на маршруте ламинации нет (ADR-0085): импорт сам
                # считает количество в штуках, отдельный тумблер не нужен.
            )
        )

    stats["route_progress"] = _merge_route_progress(*_ROUTE_PROGRESS_PARTS)

    # Остатки под незакрытые позиции. Импорт остатков коммитит сессию сам, поэтому
    # он идёт после сборки планов и до чтения заданий — дальше все объекты
    # перечитываются из БД заново.
    pending_positions = [
        position
        for plan in plans
        for name in (LIFECYCLE_DRAFT, LIFECYCLE_APPROVED)
        for position in plan.by_status[name]
    ]
    finished_stock = await db.scalar(
        select(Section).where(Section.code == FINISHED_STOCK_SECTION_CODE)
    )
    if finished_stock is None:
        raise RuntimeError(
            f"Склад готовой продукции «{FINISHED_STOCK_SECTION_CODE}» не засеян — "
            "выполните `npm run db:seed`"
        )
    stats["pending_stock"] = await _import_pending_stock(
        db,
        positions=pending_positions,
        actor=actor,
    )
    if lam_rows:
        stats["lamination_finished_stock"] = await _import_lamination_finished_stock(
            db,
            rows=lam_rows,
            section=finished_stock,
            actor=actor,
        )
    await db.flush()

    position_ids = [position.id for plan in plans for position in plan.positions]

    all_section_ids = [
        sections[code].id for code in (*DEMO_SECTION_CODES, DEMO_LAMINATION_SECTION_CODE)
    ]
    tasks_by_section: dict[int, list[WorkTask]] = {
        section_id: list(
            (
                await db.scalars(
                    select(WorkTask)
                    .join(SectionPlanLine, SectionPlanLine.id == WorkTask.section_plan_line_id)
                    .where(
                        SectionPlanLine.plan_position_id.in_(position_ids),
                        WorkTask.section_id == section_id,
                    )
                    .order_by(WorkTask.id)
                )
            ).all()
        )
        for section_id in all_section_ids
    }
    if not any(tasks_by_section.values()):
        raise RuntimeError("Релиз не создал заданий на демо-участках")

    # Дневные планы собираем из всех заданий, кроме отменённых: закрытые
    # позиции в открытом плане — это нормальный снимок (задание взяли в план,
    # потом закрыли), без них «Обзор» всегда показывал бы 0 %. Статусы после
    # прогона перечитываем из БД: объекты в сессии устарели.
    #
    # Пишем план и позиции напрямую, а не через ``create_plan``: сервис
    # запрещает добавлять уже закрытое задание, но здесь мы не создаём план
    # заново, а восстанавливаем историю, в которой задание закрылось позже.
    # Набор данных от этого не становится недостижимым через UI.
    plan_ids: list[int] = []
    planned_tasks_count: dict[int, int] = {}
    for section_id in all_section_ids:
        section_tasks = [
            task
            for task in tasks_by_section[section_id]
            if task.status != WorkTaskStatus.cancelled
        ]
        planned_tasks_count[section_id] = len(section_tasks)
        # Дата дневного плана — локальный бизнес-день демо (колонка `Date`,
        # инстанта нет). Тест зеркалит эту же шкалу и обязан меняться вместе с
        # ней (`tests/test_packing_plan_demo_seeder.py`).
        for plan_date, task_ids in _daily_plan_specs(section_tasks, date.today()):  # noqa: DTZ011 — бизнес-день демо
            plan = DailyPlan(
                section_id=section_id,
                plan_date=plan_date,
                created_by=actor.id,
            )
            db.add(plan)
            await db.flush()
            for task_id in task_ids:
                db.add(DailyPlanItem(daily_plan_id=plan.id, work_task_id=task_id))
            await db.flush()
            plan_ids.append(plan.id)
    await db.commit()

    stats.update(
        {
            "production_plan_id": plans[0].plan_id if plans else None,
            "production_plan_ids": [plan.plan_id for plan in plans],
            "positions": sum(len(plan.positions) for plan in plans),
            "positions_by_status": {
                name: sum(len(plan.by_status[name]) for plan in plans) for name in LIFECYCLES
            },
            "tasks_by_section": {
                sections[code].code: {
                    "total": len(tasks_by_section[sections[code].id]),
                    "planned": planned_tasks_count[sections[code].id],
                }
                for code in (*DEMO_SECTION_CODES, DEMO_LAMINATION_SECTION_CODE)
            },
            "daily_plans": len(plan_ids),
            "daily_plan_ids": plan_ids,
        }
    )
    return stats
