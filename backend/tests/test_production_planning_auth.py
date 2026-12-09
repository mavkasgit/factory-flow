"""Контракт входа на ручки `/api/production-planning` (issue #550).

Раньше у роутера не было общего гейта, а у читающих ручек — своего: `GET /rows`,
`/overview` и `/rows/column-values` отвечали `200` без заголовка `Authorization`.
Мутации при этом были закрыты явно, поэтому дефект не бросался в глаза: раздел
`/execution` рисовал данные, которые любой в локальной сети мог прочитать
запросом к порту `8012`.

Гейт теперь объявлен на роутере (`READER_ROLES` — минимум для всех ручек), а
пишущие ручки сохраняют свой, более узкий `WRITER_ROLES`. Тест держит две вещи:
наблюдаемый статус на живых ручках и полноту матрицы — обход маршрутов
приложения сверяется с таблицей ниже, поэтому новый путь без записи (или с
снятым гейтом) валит прогон.
"""
from __future__ import annotations

import pytest
from app.api.deps import READER_ROLES, WRITER_ROLES
from app.core.config import settings
from app.main import app
from app.models.user import UserRole
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from tests.helpers.auth import user_headers
from tests.helpers.plan import make_plan_with_positions
from tests.helpers.routes import collect_guards

#: Минимально допустимая роль на каждый путь раздела. Ключ — (метод, путь).
#: Публичных ручек у раздела нет: киоска/табло, которое читает его без входа,
#: не существует — все экраны `/execution` открываются после входа.
EXPECTED_GUARDS: dict[tuple[str, str], frozenset[UserRole]] = {
    ("GET", "/api/production-planning/rows"): READER_ROLES,
    ("GET", "/api/production-planning/rows/column-values"): READER_ROLES,
    ("GET", "/api/production-planning/rows/{position_id}"): READER_ROLES,
    ("GET", "/api/production-planning/overview"): READER_ROLES,
    ("GET", "/api/production-planning/product-wip-stats/{sku}"): READER_ROLES,
    ("POST", "/api/production-planning/rows/{position_id}/issue-preview"): READER_ROLES,
    ("POST", "/api/production-planning/rows/{position_id}/manual-pass"): WRITER_ROLES,
    ("POST", "/api/production-planning/rows/take-to-work"): WRITER_ROLES,
    ("POST", "/api/production-planning/rows/{position_id}/cancel"): WRITER_ROLES,
    ("POST", "/api/production-planning/rows/cancel-batch"): WRITER_ROLES,
    ("POST", "/api/production-planning/rows/{position_id}/restore"): WRITER_ROLES,
    ("POST", "/api/production-planning/rows/restore-batch"): WRITER_ROLES,
    ("POST", "/api/production-planning/rows/soft-delete-batch"): WRITER_ROLES,
    ("POST", "/api/production-planning/rows/manual-pass-batch"): WRITER_ROLES,
}

def _read_paths(sku: str) -> tuple[str, ...]:
    """Читающие ручки раздела; `sku` — существующий артикул для сводки."""
    return (
        "/api/production-planning/rows?limit=1",
        "/api/production-planning/rows/column-values?column=sku",
        "/api/production-planning/overview",
        f"/api/production-planning/product-wip-stats/{sku}",
    )


@pytest.fixture(autouse=True)
def _strict_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    """Модуль проверяет роли — только strict-режим.

    В dev-ветке запрос без токена достаётся `system@local` (admin), и 401 не
    отличить от «гейт пропустил».
    """
    monkeypatch.setattr(settings, "DEV_BYPASS_AUTH", False)


def test_production_planning_route_matrix_is_complete() -> None:
    """Каждый путь раздела объявляет минимально допустимую роль.

    Таблица `EXPECTED_GUARDS` — контракт: пропавший путь, новый путь без
    записи, снятый гейт и чужой набор ролей валят тест.
    """
    actual = collect_guards(app, path_prefixes=("/api/production-planning",))

    missing = set(EXPECTED_GUARDS) - set(actual)
    assert not missing, f"путь раздела пропал или переименован: {sorted(missing)}"
    unlisted = set(actual) - set(EXPECTED_GUARDS)
    assert not unlisted, f"новый путь раздела без записи в таблице гейтов: {sorted(unlisted)}"

    for key, expected in EXPECTED_GUARDS.items():
        assert actual[key] == expected, f"{key[0]} {key[1]}: ожидался {expected}, объявлен {actual[key]}"


async def test_anonymous_cannot_reach_production_planning(client: AsyncClient) -> None:
    """Без токена — 401 на всех читающих ручках раздела."""
    for url in _read_paths("ALS1103"):
        response = await client.get(url)
        assert response.status_code == 401, f"{url} → {response.status_code}"

    assert (await client.get("/api/production-planning/rows/1")).status_code == 401


async def test_all_reader_roles_read_production_planning(
    client: AsyncClient,
    session: AsyncSession,
) -> None:
    """Чтение открыто всем шести ролям: список, значения колонки, шапка, деталь."""
    _, positions, _ = await make_plan_with_positions(session, "FG-AUTH-PP", 1)
    position_id = positions[0].id
    read_paths = _read_paths("FG-AUTH-PP")

    for role in READER_ROLES:
        _, headers = await user_headers(session, role, f"pp_reader_{role.value}")

        for url in read_paths:
            response = await client.get(url, headers=headers)
            assert response.status_code == 200, f"{role.value}: {url} → {response.status_code}"

        detail = await client.get(
            f"/api/production-planning/rows/{position_id}", headers=headers
        )
        assert detail.status_code == 200, f"{role.value}: деталь → {detail.status_code}"


async def test_writer_gate_stays_narrower_than_reader_on_mutations(
    client: AsyncClient,
    session: AsyncSession,
) -> None:
    """Общий гейт роутера не расширяет пишущие ручки: planner читает, но не пишет.

    `planner` входит в `READER_ROLES` и не входит в `WRITER_ROLES` — если
    объявленный на `POST` более узкий гейт перекрыт общим, мутация вернёт не
    `403`, и тест это поймает.
    """
    _, planner = await user_headers(session, UserRole.planner, "pp_planner")
    _, admin = await user_headers(session, UserRole.admin, "pp_admin")
    _, positions, _ = await make_plan_with_positions(session, "FG-AUTH-PP-WRITE", 1)
    position_id = positions[0].id

    mutations = [
        ("post", "/api/production-planning/rows/take-to-work", {"position_ids": [position_id]}),
        ("post", f"/api/production-planning/rows/{position_id}/cancel", None),
        ("post", "/api/production-planning/rows/cancel-batch", {"position_ids": [position_id]}),
    ]
    for method, url, body in mutations:
        response = await getattr(client, method)(
            url, headers=planner, **({"json": body} if body is not None else {})
        )
        assert response.status_code == 403, f"planner: {method.upper()} {url} → {response.status_code}"

    # admin входит и в READER_ROLES, и в WRITER_ROLES — гейт его пропускает.
    response = await client.post(
        "/api/production-planning/rows/cancel-batch",
        json={"position_ids": [position_id]},
        headers=admin,
    )
    assert response.status_code not in (401, 403), response.text
    assert response.status_code < 500, response.text
