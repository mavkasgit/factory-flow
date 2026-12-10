"""SKU Ш-профиля по записи 1С: ``Ш-15,6_8,8`` → ``Ш-15,6*8,8*6``.

В 1С артикул записан тремя числами через ``*``: ``Ш-обр 15,6*8,8*6  3,0м
алюминий``. В каталоге KTM он хранился как ``Ш-15,6_8,8`` (два числа, ``_``
вместо разделителя) — не совпадал с 1С ни размером, ни написанием.

Меняем один артикул: он ищется по старому SKU (на проде и dev это `id=186`),
поэтому миграция одинаково работает на стендах и на пустом каталоге — no-op.

1. ``sku`` — канон 1С: ``Ш-15,6*8,8*6``;
2. ``name`` — ``Профиль Ш-обр 15,6*8,8*6``;
3. ``aliases`` — старые написания (``Ш-15,6_8,8``) и промежуточное
   (``Ш-15,6*8,8``) остаются для поиска и истории;
4. пути слотов фото — по правилу имени файла: ``*`` недопустим на NTFS
   (storage — bind-mount), поэтому сегмент SKU в имени файла санитизирован
   в ``Ш-15,6_8,8_6`` (см. ``app/services/photo_slots.py``).

Файлы в storage переименовываются тем же шагом, что и миграция (в dev и prod —
вручную, имена перечислены в ``report.md`` changeset'а ``#575-sh-profile-1c-sku``).
Если на другом стенде файлы не переименовать, путь в БД останется валидным, а
картинка по нему не найдётся: миграция данных файловую систему не трогает.

Миграция терпима к пустому каталогу: на свежей БД (миграции → сиды → импорт
каталога) артикула ещё нет, и правка становится no-op — данные приезжают уже
из реестра с новым SKU. Если артикул с новым SKU уже существует, upgrade
падает, а не создаёт дубль.

``downgrade`` возвращает SKU, имя и пути слотов; добавленный алиас ``Ш-15,6*8,8``
снимается, ``Ш-15,6_8,8`` остаётся (он и был историческим написанием).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "093_sh_profile_star_sku"
#: 092 (`plan_position_route_resolved`) — предыдущая в цепочке.
down_revision: str | None = "092_plan_position_route_resolved"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_SKU = "Ш-15,6_8,8"
_NEW_SKU = "Ш-15,6*8,8*6"
_OLD_NAME = "Профиль Ш-обр 15,6*8,8"
_NEW_NAME = "Профиль Ш-обр 15,6*8,8*6"

#: Сегмент SKU в имени файла после санитайзера (``*`` → ``_``).
_OLD_FILE_TOKEN = "Ш-15,6_8,8"
_NEW_FILE_TOKEN = "Ш-15,6_8,8_6"

_UPGRADE = f"""
DO $$
DECLARE
    target_id bigint;
BEGIN
    SELECT id INTO target_id FROM products WHERE sku = '{_OLD_SKU}';

    IF target_id IS NULL THEN
        RETURN;  -- каталог ещё не загружен или артикул удалён: менять нечего
    END IF;

    IF EXISTS (
        SELECT 1 FROM products
        WHERE sku = '{_NEW_SKU}' AND id <> target_id
    ) THEN
        RAISE EXCEPTION 'артикул {_NEW_SKU} уже существует: слияние вручную';
    END IF;

    UPDATE products
    SET sku = '{_NEW_SKU}',
        name = '{_NEW_NAME}',
        photo_full = replace(
            photo_full,
            'products/{_OLD_FILE_TOKEN}_' || target_id || '_',
            'products/{_NEW_FILE_TOKEN}_' || target_id || '_'
        ),
        photo_thumb = replace(
            photo_thumb,
            'products/{_OLD_FILE_TOKEN}_' || target_id || '_',
            'products/{_NEW_FILE_TOKEN}_' || target_id || '_'
        ),
        drawing_full = replace(
            drawing_full,
            'products/{_OLD_FILE_TOKEN}_' || target_id || '_',
            'products/{_NEW_FILE_TOKEN}_' || target_id || '_'
        ),
        aliases = ARRAY(
            SELECT DISTINCT a
            FROM unnest(
                aliases || ARRAY['{_OLD_SKU}', 'Ш-15,6*8,8']::varchar[]
            ) AS a
        )
    WHERE id = target_id;
END $$;
"""

_DOWNGRADE = f"""
DO $$
DECLARE
    target_id bigint;
BEGIN
    SELECT id INTO target_id FROM products WHERE sku = '{_NEW_SKU}';

    IF target_id IS NULL THEN
        RETURN;
    END IF;

    UPDATE products
    SET sku = '{_OLD_SKU}',
        name = '{_OLD_NAME}',
        photo_full = replace(
            photo_full,
            'products/{_NEW_FILE_TOKEN}_' || target_id || '_',
            'products/{_OLD_FILE_TOKEN}_' || target_id || '_'
        ),
        photo_thumb = replace(
            photo_thumb,
            'products/{_NEW_FILE_TOKEN}_' || target_id || '_',
            'products/{_OLD_FILE_TOKEN}_' || target_id || '_'
        ),
        drawing_full = replace(
            drawing_full,
            'products/{_NEW_FILE_TOKEN}_' || target_id || '_',
            'products/{_OLD_FILE_TOKEN}_' || target_id || '_'
        ),
        aliases = ARRAY(
            SELECT DISTINCT a FROM unnest(aliases) AS a
            WHERE a <> 'Ш-15,6*8,8'
        )
    WHERE id = target_id;
END $$;
"""


def upgrade() -> None:
    op.execute(_UPGRADE)


def downgrade() -> None:
    op.execute(_DOWNGRADE)
