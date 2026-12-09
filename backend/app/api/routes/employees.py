from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_role
from app.api.pagination import page_limit
from app.core.database import get_db
from app.models.user import User, UserRole
from app.schemas.column_values import ColumnValuesOut
from app.schemas.employees import (
    EmployeeListOut,
    EmployeeOut,
    SyncPreviewOut,
)
from app.services.column_values import UnknownColumnValueField
from app.services.hrms_employees import (
    HrmsSyncError,
    get_employee_column_values,
    list_employees,
    preview_sync,
    sync_employees,
)

router = APIRouter(prefix="/employees", tags=["employees"])


@router.get("", response_model=EmployeeListOut)
async def get_employees(
    limit: int = page_limit(),
    offset: int = Query(default=0, ge=0),
    search: str | None = Query(default=None),
    sort: str | None = Query(
        default=None,
        description="Сортировка списком правил field:asc|desc через запятую, например sort=department:asc,name:desc",
    ),
    department: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    _current_user: User = Depends(require_role([UserRole.admin])),
) -> EmployeeListOut:
    """Получить кешированный список сотрудников HRMS с пагинацией."""
    employees, total, synced_at = await list_employees(
        db,
        limit=limit,
        offset=offset,
        sort=sort,
        search=search,
        department=department,
    )
    return EmployeeListOut(
        employees=[
            EmployeeOut(
                id=e.id,
                hrms_id=e.hrms_id,
                name=e.name,
                tab_number=e.tab_number,
                position=e.position,
                department=e.department,
            )
            for e in employees
        ],
        total=total,
        limit=limit,
        offset=offset,
        synced_at=synced_at,
    )


@router.get("/column-values", response_model=ColumnValuesOut)
async def get_employee_column_values_endpoint(
    column: str = Query(
        description="Column field: department — единственная колонка с попапером фильтра"
    ),
    search: str | None = Query(default=None),
    department: str | None = Query(
        default=None,
        description="Column filter: снимается — список не схлопывается к выбранному",
    ),
    limit: int = Query(default=1000, ge=1, le=1000),
    db: AsyncSession = Depends(get_db),
    _current_user: User = Depends(require_role([UserRole.admin])),
) -> ColumnValuesOut:
    """Значения колонки попапера по всей выборке, а не по загруженной странице.

    Пагинация и сортировка списка не принимаются: они меняют страницу, а не
    домен. Фильтр самой колонки снимается, чтобы список не схлопывался к уже
    выбранному значению.
    """
    try:
        values = await get_employee_column_values(
            db,
            column=column,
            limit=limit,
            search=search,
            department=department,
        )
    except UnknownColumnValueField as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return ColumnValuesOut(**values)


@router.post("/sync", response_model=EmployeeListOut)
async def post_sync(
    db: AsyncSession = Depends(get_db),
    _current_user: User = Depends(require_role([UserRole.admin])),
) -> EmployeeListOut:
    """Синхронизировать кеш сотрудников из HRMS."""
    try:
        employees, synced_at = await sync_employees(db)
    except HrmsSyncError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
    return EmployeeListOut(
        employees=[
            EmployeeOut(
                id=e.id,
                hrms_id=e.hrms_id,
                name=e.name,
                tab_number=e.tab_number,
                position=e.position,
                department=e.department,
            )
            for e in employees
        ],
        total=len(employees),
        limit=len(employees),
        offset=0,
        synced_at=synced_at,
    )


@router.post("/sync/preview", response_model=SyncPreviewOut)
async def post_sync_preview(
    db: AsyncSession = Depends(get_db),
    _current_user: User = Depends(require_role([UserRole.admin])),
) -> SyncPreviewOut:
    """Предпросмотр синхронизации: diff БЕЗ записи в БД."""
    try:
        preview = await preview_sync(db)
    except HrmsSyncError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
    return preview
