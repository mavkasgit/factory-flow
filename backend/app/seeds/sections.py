from __future__ import annotations

# Справочник участков и операций завода (данные, а не код — ADR-0010).
# Конвертация в typed PlantConfig-модели — единственная, в canon/registry.py.
# Сырые dict'ы/кортежи живут здесь (authoring-модуль), а не в седерах.

SECTIONS_DATA = [
    {"code": "RAW_STOCK", "is_output_default": False, "name": "Склад сырья", "sort_order": 10, "type": "raw_stock", "icon": "Warehouse", "icon_color": "#F59E0B"},
    {"code": "DRILLING", "is_output_default": False, "name": "Сверловка", "sort_order": 20, "type": "production", "icon": "Drill", "icon_color": "#3B82F6"},
    {"code": "PRESSING", "is_output_default": False, "name": "Пресс", "sort_order": 30, "type": "production", "icon": "Anvil", "icon_color": "#EF4444"},
    {"code": "SHOT_BLAST", "is_output_default": False, "name": "Дробеструй", "sort_order": 40, "type": "production", "icon": "SprayCan", "icon_color": "#6B7280"},
    {"code": "PREP_STOCK", "is_output_default": False, "name": "Склад подготовки", "sort_order": 45, "type": "wip_stock", "icon": "PackageX", "icon_color": "#7C3AED"},
    {"code": "ANODIZING", "is_output_default": False, "name": "Анодирование", "sort_order": 50, "type": "production", "icon": "FlaskConical", "icon_color": "#06B6D4"},
    {"code": "LAMINATION", "is_output_default": False, "name": "Ламинация", "sort_order": 55, "type": "production", "icon": "BetweenHorizontalStart", "icon_color": "#8B5CF6"},
    {"code": "WIP_STOCK", "is_output_default": False, "name": "Склад полуфабриката", "sort_order": 60, "type": "wip_stock", "icon": "Boxes", "icon_color": "#84CC16"},
    {"code": "SAWING", "is_output_default": False, "name": "Пила", "sort_order": 70, "type": "production", "icon": "Fan", "icon_color": "#F97316"},
    {"code": "PACKING", "is_output_default": False, "name": "Упаковка", "sort_order": 80, "type": "production", "icon": "Package", "icon_color": "#10B981"},
    {"code": "FINISHED_STOCK", "is_output_default": True, "name": "Склад готовой продукции", "sort_order": 90, "type": "finished_stock", "icon": "Container", "icon_color": "#065F46"},
    {"code": "SHIPMENT", "is_output_default": False, "name": "К отгрузке", "sort_order": 100, "type": "finished_stock", "icon": "Truck", "icon_color": "#7C3AED"},
    {"code": "SHIPPED", "is_output_default": False, "name": "Отправлено", "sort_order": 110, "type": "terminal", "icon": "CheckCircle", "icon_color": "#059669"},
]

# Operations for each section: (group_code, group_name, sort_order, op_code, op_name, is_significant, icon, icon_color, resolver_type, resolver_config, operation_type)
# group_code=None means the operation has no group (standalone).
# op_code=None means this is a placeholder operation (resolved dynamically).
# resolver_type=None means the operation code is explicit (no resolution needed).
# operation_type='transport' marks warehouse-issue/receive ops (they don't represent real work).

SECTION_OPS: dict[str, list[tuple[str | None, str | None, int, str | None, str, bool, str | None, str | None, str | None, dict, str]]] = {
    "RAW_STOCK": [
        ("RAW_STOCK", "Выдача сырья", 10, "ISSUE_RAW", "Выдача сырья", False, "Package", "#F59E0B", None, {}, "transport"),
    ],
    "DRILLING": [
        ("DRILLING", "Сверловка", 10, "DRILL", "Сверловка", True, "Drill", "#3B82F6", None, {}, "production"),
    ],
    "PRESSING": [
        ("PRESSING", "Пресс", 10, "PRESS_WINDOW", "Окно", True, "LetterO", "#EF4444", None, {}, "production"),
        ("PRESSING", "Пресс", 10, "PRESS_COMB", "Гребенка", True, "LetterSh", "#F97316", None, {}, "production"),
    ],
    "SHOT_BLAST": [
        ("SHOT_BLAST", "Дробеструй", 10, "SHOT", "Дробеструй", True, "SprayCan", "#6B7280", None, {}, "production"),
    ],
    "PREP_STOCK": [
        ("PREP_STOCK", "Передача на склад подготовки", 10, "MOVE_TO_PREP_STOCK", "Передача на склад подготовки", False, "Truck", "#7C3AED", None, {}, "transport"),
    ],
    "ANODIZING": [
        # Финальная палитра 19.11.2026 (сверена с «Экранчиком», 14 строк):
        # семьи, которые книга не различает, носят один hex; светлая шампань
        # желтее холодной стали, светлая бронза — тёмно-коричневая и светлее
        # чистой бронзы, C44 на шаг глубже C41, старая медь — красное золото.
        ("ANODIZING", "Анодирование", 10, "ANOD_01", "Серебро", True, None, "#E7EBEE", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "ANOD_02", "Золото", True, None, "#FFD700", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "ANOD_03", "Бронза", True, None, "#8B5A2B", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "ANOD_05", "Чёрный", True, None, "#1C1C1C", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "ANOD_06", "Шампань", True, None, "#AEA895", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "ANOD_07", "Медь", True, None, "#AE5128", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "ANOD_08", "Титан", True, None, "#878681", None, {}, "production"),
        # Веер ClassicELOX (T-378, спека 0003): код цвета — это и есть код
        # операции, порядковых ANOD_09… нет. Старые ANOD_0x выше остаются на
        # месте (код и название не меняются): они уже стоят в маршрутах и
        # правилах, переименование сломало бы их. `ANOD_04` не существует и не
        # добавляется. Hex снят с бумажного веера и справочный: зависит от
        # сплава и освещения.
        ("ANODIZING", "Анодирование", 10, "C0", "Серебро", True, None, "#E7EBEE", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C35", "Чёрный", True, None, "#1C1C1C", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "S120-0", "Золото", True, None, "#FFD700", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "S120-2", "Старое золото", True, None, "#D7C04B", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C31", "Светлая шампань", True, None, "#DCD6BC", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C32", "Тёмная шампань", True, None, "#AEA895", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C33", "Светлая бронза", True, None, "#8F6F4A", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C34", "Тёмная бронза", True, None, "#8B5A2B", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C41", "Медь", True, None, "#7F1D1D", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C44", "Тёмная медь", True, None, "#6E1616", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C51", "Нержавеющая сталь", True, None, "#A3B3C4", None, {}, "production"),
        ("ANODIZING", "Анодирование", 10, "C54", "Тёмный титан", True, None, "#766D6D", None, {}, "production"),
        # Растрав — операция участка, а не только локальная строка Экранчика:
        # справочник цветов должен совпадать с KTM целиком, включая `RST`.
        ("ANODIZING", "Анодирование", 10, "RST", "растрав", True, None, "#B8B8B8", None, {}, "production"),

        ("PACK", "Упаковка", 20, "PACK_STRETCH", "Стрейч", True, None, "#0891B2", None, {}, "production"),
        ("PACK", "Упаковка", 20, "PACK_SPUNBOND", "Спанбонд", True, None, "#06B6D4", None, {}, "production"),
    ],
    "LAMINATION": [
        # Справочник цветов ламинированных порогов (#491, ОСВ 27.11.2026):
        # код операции = код цвета 1С (`LAM_<цвет>`), цвет — операция, а не
        # артикул (ADR-0077). Иконки и hex пока пустые: палитра будет вместе с
        # файлами, поэтому здесь `icon=None`/`icon_color=None`. `LAM_TRIM`
        # (торцовка) не заводим: торцовка — базовая операция участка резки
        # (`SAW`), а не ламинации (ADR-0086).
        # Маршрутов и правил выбора нет — секции в `route_sections` не место.
        # #505: цвета `012` (дуб вайт), `314` (графит) и `621` (вяз каньон)
        # пришли из полного скана ОСВ по всем сериям «Порог алюм.».
        ("LAMINATION", "Ламинация", 10, "LAM_012", "Ламинация: Дуб вайт", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_013", "Ламинация: Белый", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_017", "Ламинация: Дуб", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_018", "Ламинация: Дуб натуральный", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_106", "Ламинация: Дуб сибириана", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_107", "Ламинация: Орех светлый", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_117", "Ламинация: Дуб деревенский", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_301", "Ламинация: Клен северный", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_307", "Ламинация: Дуб топаз", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_308", "Ламинация: Орех золотой", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_310", "Ламинация: Орех темный", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_313", "Ламинация: Черное дерево", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_314", "Ламинация: Графит", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_408", "Ламинация: Ясень темный", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_409", "Ламинация: Ясень белый", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_410", "Ламинация: Дуб кантри", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_415", "Ламинация: Дуб светлый", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_417", "Ламинация: Дуб золотой", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_418", "Ламинация: Дуб античный", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_614", "Ламинация: Дуб грэй", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_615", "Ламинация: Дуб верден", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_616", "Ламинация: Дуб ваниль", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_617", "Ламинация: Дуб беленый", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_618", "Ламинация: Дуб снежный", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_619", "Ламинация: Дуб каньон", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_620", "Ламинация: Дуб тобакко", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_621", "Ламинация: Вяз каньон", True, None, None, None, {}, "production"),
        ("LAMINATION", "Ламинация", 10, "LAM_717", "Ламинация: Дуб глина", True, None, None, None, {}, "production"),
    ],
    "WIP_STOCK": [
        ("WIP_STOCK", "Передача на склад", 10, "MOVE_TO_WIP", "Передача на склад полуфабриката", False, "Truck", "#84CC16", None, {}, "transport"),
    ],
    "SAWING": [
        # Базовая операция участка резки — торцовка (`SAW`, ADR-0086): без
        # раскроя по длине выравнивается торец, длина не меняется.
        ("SAWING", "Резка", 10, "SAW", "Торцовка", True, "Fan", "#F97316", None, {}, "production"),
        # Раскрой по целевой длине. Операции идут после базовой `SAW` в её же
        # группе: строка без раскроя получает дефолт группы — «Торцовка»,
        # а не первую попавшуюся по длине (#226).
        ("SAWING", "Резка", 20, "SAW_0900", "Резка на 0,9 м", True, "Fan", "#F97316", None, {}, "production"),
        ("SAWING", "Резка", 20, "SAW_1350", "Резка на 1,35 м", True, "Fan", "#F97316", None, {}, "production"),
        ("SAWING", "Резка", 20, "SAW_1800", "Резка на 1,8 м", True, "Fan", "#F97316", None, {}, "production"),
        ("SAWING", "Резка", 20, "SAW_2700", "Резка на 2,7 м", True, "Fan", "#F97316", None, {}, "production"),
        # Раскрой в несколько длин (2,7 → 1,8 + 0,9, #277) — одна операция на
        # любой набор: длины и их число живут в выходах позиции (`cut_layout`),
        # а не в коде операции. Перечислять длины кодами нельзя — ни по числу
        # выходов, ни по значению длины (каталог SAW_xxxx конечен).
        ("SAWING", "Резка", 30, "SAW_MULTI", "Резка на несколько длин", True, "Fan", "#F97316", None, {}, "production"),
        # Рез в одну длину любой длины (0,45, 2,25, …): выше в группе — четыре
        # стандартные длины, они и выигрывают у правила-фолбэка (#277).
        ("SAWING", "Резка", 40, "SAW_CUT", "Резка в размер", True, "Fan", "#F97316", None, {}, "production"),
    ],
    "PACKING": [
        ("PACKING", "Упаковка", 10, "PACK", "Упаковка", True, "Package", "#10B981", None, {}, "production"),
        # Вид и сборка упаковки — те же операции участка, что и базовая упаковка:
        # колонка плана различает склейку и рассеиватель, поэтому операцию
        # назначает правило, а дефолтом группы остаётся `PACK` (#226).
        ("PACKING", "Упаковка", 20, "PACK_GLUE", "Склейка", True, "Package", "#0EA5E9", None, {}, "production"),
        ("PACKING", "Упаковка", 20, "PACK_LENS", "Установка рассеивателя", True, "PackageOpen", "#8B5CF6", None, {}, "production"),
    ],
    "FINISHED_STOCK": [
        ("FINISHED_STOCK", "Склад ГП", 10, "FG_WH", "Склад готовой продукции", False, "Container", "#065F46", None, {}, "transport"),
    ],
    "SHIPMENT": [
        ("SHIPMENT", "К отгрузке", 10, "SHIPMENT", "К отгрузке", False, "PackageOpen", "#8B5CF6", None, {}, "transport"),
    ],
    "SHIPPED": [
        ("SHIPPED", "Отправлено", 10, "SENT", "Отправлено", False, "PackageCheck", "#EC4899", None, {}, "transport"),
    ],
}

# Заводская настройка (ADR-0002): какие операции трансформируют габариты
# (резка: один вход → несколько выходов разной длины). Ядро читает маркер
# из справочника/этапа маршрута, а не сравнивает код секции со строкой.
TRANSFORMING_SECTION_OPS: set[tuple[str, str]] = {
    ("SAWING", "SAW"),
    # Резка на конкретную длину трансформирует габариты так же, как «просто
    # резка»: одна заготовка → выходы разной длины (ADR-0002).
    ("SAWING", "SAW_0900"),
    ("SAWING", "SAW_1350"),
    ("SAWING", "SAW_1800"),
    ("SAWING", "SAW_2700"),
    # Раскрой в несколько длин трансформирует габариты так же: одна заготовка →
    # несколько выходов разной длины (#277).
    ("SAWING", "SAW_MULTI"),
    # Рез в одну длину любой длины трансформирует габариты так же (#277).
    ("SAWING", "SAW_CUT"),
}

# field_map для table-driven upsert (ADR-0010): живут рядом с данными,
# которые описывают. ORM-атрибут → ключ в строке данных.
SECTIONS_FIELD_MAP = {
    "code": "code",
    "is_output_default": "is_output_default",
    "name": "name",
    "sort_order": "sort_order",
    "type": "type",
    "icon": "icon",
    "icon_color": "icon_color",
    "is_active": "is_active",
}

SECTION_OPERATIONS_FIELD_MAP = {
    "operation_code": "operation_code",
    "operation_name": "operation_name",
    "is_significant": "is_significant",
    "icon": "icon",
    "icon_color": "icon_color",
    "group_code": "group_code",
    "group_name": "group_name",
    "sort_order": "sort_order",
    "resolver_type": "resolver_type",
    "resolver_config": "resolver_config",
    "operation_type": "operation_type",
}
