import csv
import io
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
import zipfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlparse

import anyio
from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from fastapi.responses import FileResponse
from openpyxl import Workbook
from pydantic import BaseModel

from app.api.deps import require_role
from app.core.config import settings
from app.core.database import engine
from app.core.sorting import SortClause, parse_sort, sort_items
from app.models.user import UserRole
from app.services import column_values

logger = logging.getLogger("app.backups")

# Политика — admin-only (issue #409): бэкап читает и перезаписывает весь диск
# приложения, поэтому гейт висит на роутере, а не на каждой ручке — новая
# ручка бэкапов получает проверку по умолчанию. Dev/e2e-стенд работает через
# общий `DEV_BYPASS_AUTH` в `get_current_user`, отдельного флага нет.
# Тест-матрица: `tests/test_backups_auth.py`.
router = APIRouter(
    prefix="/backups",
    tags=["backups"],
    dependencies=[Depends(require_role([UserRole.admin]))],
)

BACKUPS_DIR = Path(settings.BACKUPS_PATH)
BACKUPS_DIR.mkdir(parents=True, exist_ok=True)

BACKUP_DUMP_NAME = "database.dump"
BACKUP_MANIFEST_NAME = "manifest.json"
BACKUP_TABLE_EXPORTS_DIR = "exports/tables"

# Динамический маппинг папок хранения для HRMS и KTM-2000
_STORAGE_MAPPING = {
    "ORDERS_PATH": "orders",
    "STAFFING_PATH": "staffing",
    "TEMPLATES_PATH": "templates",
    "PERSONAL_FILES_PATH": "personal",
    "IMPORT_STORAGE_DIR": "imports",
    "PRODUCT_PHOTO_DIR": "products",
}
BACKUP_STORAGE_DIRS = {
    val: key for key, val in _STORAGE_MAPPING.items() if hasattr(settings, key)
}

BACKUP_JOBS: dict[str, dict] = {}
BACKUP_JOBS_LOCK = threading.Lock()

# ─── Сортировка списка бэкапов ─────────────────────────────────────────
# Бэкапы — это файлы на диске, а не строки БД, поэтому сортировка идёт
# в Python: sort_items, а не apply_sort. Таблица «поле ?sort= → ключ
# сортировки» — тот же единый контракт, она же — источник истины для
# валидации (поле вне таблицы — 400, а не молчаливый фолбэк).
#
# Ключ приводит значение к сравнимому типу ВНУТРИ своего поля: size — int,
# остальные — str. Между разными полями ключи не сравниваются, каждый
# приоритет сортируется своим же правилом.
_SORT_KEYS: dict[str, Callable[[dict], object]] = {
    "filename": lambda item: str(item.get("filename") or ""),
    "db_name": lambda item: str(item.get("db_name") or ""),
    "backup_type": lambda item: str(item.get("backup_type") or "manual"),
    "size": lambda item: int(item.get("size") or 0),
    "created_at": lambda item: str(item.get("created_at") or ""),
    "comment": lambda item: str(item.get("comment") or ""),
}

# Курируемый набор полей сортировки: контракт для фронта. Выводится из
# таблицы ключей, а не живёт отдельно.
VALID_SORT_FIELDS = frozenset(_SORT_KEYS)

# Пустые значения НЕ отправляются в конец: ключи отдают не-None строки,
# а пустая строка — это обычное значение. Иначе пришлось бы менять порядок
# строк относительно прежнего поведения (пустой комментарий сортировался
# первым), а менять порядок без решения владельца нельзя.
_SORT_NULLS_LAST_FIELDS: tuple[str, ...] = ()

# Порядок по умолчанию — тот же, что давал sort_by=created_at&sort_order=desc.
_SORT_DEFAULT = SortClause("created_at", "desc")

# ─── Справочник значений колонки (#540) ────────────────────────────────
# Бэкапы — файлы на диске, поэтому домен считается в Python по тем же
# элементам, из которых строятся строки. Значение — ровно то, что печатает
# `ColumnSpec.cellValue` (`features/settings/lib/backupColumns.ts`): «Размер» —
# число строкой, пустой комментарий — «—», тип по умолчанию — `manual`.
_COLUMN_VALUES: dict[str, Callable[[dict], str]] = {
    "filename": lambda item: str(item.get("filename") or ""),
    "db_name": lambda item: str(item.get("db_name") or ""),
    "backup_type": lambda item: str(item.get("backup_type") or "manual"),
    "size": lambda item: str(int(item.get("size") or 0)),
    "created_at": lambda item: str(item.get("created_at") or ""),
    "comment": lambda item: str(item.get("comment") or "—"),
}

#: Колонки, для которых сервер отдаёт справочник значений. Выводится из
#: таблицы выше: объявить колонку и не резолвить её нельзя. Список совпадает с
#: `VALID_SORT_FIELDS` не случайно: у каждой колонки бэкапов есть и попапер
#: фильтра, и сортировка, а имя параметра фильтра совпадает с полем колонки.
BACKUP_COLUMN_VALUE_FIELDS = frozenset(_COLUMN_VALUES)



def _get_db_name() -> str:
    """Извлекает имя БД из DATABASE_URL."""
    url = settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://")
    return url.split("/")[-1]


def _get_project_name() -> str:
    """Определяет имя проекта на основе имени БД."""
    db_name = _get_db_name()
    return db_name.split("_")[0]


def _get_db_connection(db_name: str | None = None) -> tuple[list[str], dict[str, str]]:
    """Возвращает CLI-аргументы подключения и env для PostgreSQL tools."""
    parsed = urlparse(settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
    user = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    host = parsed.hostname or "localhost"
    port = str(parsed.port or 5432)
    database = db_name or parsed.path.lstrip("/")

    env = os.environ.copy()
    env["PGCLIENTENCODING"] = "UTF8"
    if password:
        env["PGPASSWORD"] = password
    return ["-h", host, "-p", port, "-U", user, "-d", database], env


def _docker_container_available() -> bool:
    """Проверяет, доступен ли Docker и запущен ли контейнер PostgreSQL."""
    try:
        result = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, check=False, timeout=10
        )
        return settings.POSTGRES_CONTAINER_NAME in result.stdout
    except (OSError, subprocess.SubprocessError):
        # Нет docker в PATH (OSError) или он не ответил за timeout
        # (SubprocessError): контейнер считаем недоступным. Широкий
        # `except Exception` глушил бы и ошибки самого кода.
        return False


def _run_postgres_cmd_docker(cmd: list[str], db_name: str | None = None) -> subprocess.CompletedProcess:
    """Fallback: выполняет PostgreSQL-команду через docker exec внутрь контейнера БД."""
    if not _docker_container_available():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"PostgreSQL client tools недоступны, а контейнер {settings.POSTGRES_CONTAINER_NAME} не запущен.",
        )

    connection_args, env = _get_db_connection(db_name)
    
    # Для выполнения внутри контейнера переопределяем хост на localhost и порт на 5432
    docker_connection_args = list(connection_args)
    try:
        host_idx = docker_connection_args.index("-h")
        docker_connection_args[host_idx + 1] = "localhost"
    except ValueError:
        pass
    try:
        port_idx = docker_connection_args.index("-p")
        docker_connection_args[port_idx + 1] = "5432"
    except ValueError:
        pass

    password = env.get("PGPASSWORD", "")

    docker_base = ["docker", "exec", "-i"]
    if password:
        docker_base.extend(["-e", f"PGPASSWORD={password}"])
    docker_base.append(settings.POSTGRES_CONTAINER_NAME)

    tool = cmd[0]

    if tool == "pg_dump":
        args = list(cmd[1:])
        filepath = None
        if "-f" in args:
            idx = args.index("-f")
            filepath = args[idx + 1]
            args.pop(idx)      # remove -f
            args.pop(idx)      # remove filepath
        docker_cmd = docker_base + ["pg_dump"] + args + docker_connection_args
        result = subprocess.run(
            docker_cmd, capture_output=True, text=False, timeout=300,
            check=False,  # returncode разбирает вызывающий, как у обычного subprocess.run
        )
        if result.returncode == 0 and filepath:
            Path(filepath).write_bytes(result.stdout)
        return subprocess.CompletedProcess(
            args=result.args,
            returncode=result.returncode,
            stdout=result.stdout.decode("utf-8", errors="replace") if result.stdout else "",
            stderr=result.stderr.decode("utf-8", errors="replace") if result.stderr else "",
        )

    if tool == "pg_restore":
        args = list(cmd[1:])
        filepath = None
        if args and not args[-1].startswith("-"):
            filepath = args[-1]
            args = args[:-1]
        docker_cmd = docker_base + ["pg_restore"] + args + docker_connection_args
        if filepath:
            file_bytes = Path(filepath).read_bytes()
            result = subprocess.run(
                docker_cmd, input=file_bytes, capture_output=True, text=False, timeout=300,
                check=False,  # returncode разбирает вызывающий, как у обычного subprocess.run
            )
        else:
            result = subprocess.run(
                docker_cmd, capture_output=True, text=False, timeout=300,
                check=False,  # returncode разбирает вызывающий, как у обычного subprocess.run
            )
        return subprocess.CompletedProcess(
            args=result.args,
            returncode=result.returncode,
            stdout=result.stdout.decode("utf-8", errors="replace") if result.stdout else "",
            stderr=result.stderr.decode("utf-8", errors="replace") if result.stderr else "",
        )

    # psql и прочие
    docker_cmd = docker_base + [tool] + cmd[1:] + docker_connection_args
    result = subprocess.run(
        docker_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300,
        check=False,  # returncode разбирает вызывающий, как у обычного subprocess.run
    )
    return result


def _running_inside_docker() -> bool:
    """Проверяет, запущен ли процесс внутри Docker-контейнера."""
    return Path("/.dockerenv").exists()


def _run_postgres_cmd(cmd: list[str], db_name: str | None = None) -> subprocess.CompletedProcess:
    """Выполняет pg_dump/pg_restore/psql локально или через Docker fallback."""
    if _running_inside_docker():
        parsed = urlparse(settings.DATABASE_URL.replace("postgresql+asyncpg://", "postgresql://"))
        user = unquote(parsed.username or "")
        password = unquote(parsed.password or "")
        host = parsed.hostname or "localhost"
        port = str(parsed.port or 5432)
        database = db_name or parsed.path.lstrip("/")

        env = os.environ.copy()
        env["PGCLIENTENCODING"] = "UTF8"
        if password:
            env["PGPASSWORD"] = password

        full_cmd = cmd + ["-h", host, "-p", port, "-U", user, "-d", database]
        try:
            return subprocess.run(full_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, check=False, timeout=300)
        except subprocess.TimeoutExpired:
            raise HTTPException(
                status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                detail=f"Команда {cmd[0]} превысила время ожидания (5 минут).",
            )

    connection_args, env = _get_db_connection(db_name)
    full_cmd = [cmd[0], *connection_args, *cmd[1:]]
    try:
        result = subprocess.run(
            full_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=300,
            env=env,
        )
        return result
    except FileNotFoundError:
        return _run_postgres_cmd_docker(cmd, db_name)
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Команда превысила время ожидания (5 минут).",
        )


def _get_all_tables(db_name: str | None = None) -> list[str]:
    """Возвращает список всех пользовательских таблиц в public-схеме."""
    result = _run_postgres_cmd([
        "psql", "-t", "-A",
        "-c", "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename NOT LIKE 'pg_%' AND tablename NOT LIKE 'sql_%' ORDER BY tablename;"
    ], db_name)
    if result.returncode != 0:
        logger.warning("Failed to get table list: %s", result.stderr)
        return []
    tables = [line.strip() for line in result.stdout.strip().split("\n") if line.strip()]
    return tables


def _get_current_preview(db_name: str | None = None) -> dict:
    """Анализ текущей БД: считает записи во всех таблицах."""
    tables = _get_all_tables(db_name)
    stats: dict[str, int] = {}
    for table in tables:
        count_result = _run_postgres_cmd(["psql", "-t", "-A", "-c", f"SELECT COUNT(*) FROM \"{table}\";"], db_name)
        try:
            stats[table] = int(count_result.stdout.strip())
        except (ValueError, TypeError):
            stats[table] = 0
    return {
        "source_db": _get_db_name(),
        # `backup_timestamp` — одна шкала на все свои сайты (здесь, в
        # `_preview_dump_file` и в fallback'ах preview): aware-UTC, чтобы
        # кэш из меты и значение «сейчас» не разъезжались по виду строки.
        "backup_timestamp": datetime.now(UTC).isoformat(),
        "tables": stats,
        "storage": _storage_summary(),
    }


def _backup_file_path(filename: str) -> Path:
    """Путь к файлу бэкапа по имени из запроса — строго внутри ``BACKUPS_DIR``.

    Имя приходит из URL. Роутер не пропускает ``/`` в path-параметре, но на
    Windows разделителем работает и ``\\``: ``..\\..\\secret`` доезжает до
    ``Path`` одной компонентой и выводит за каталог бэкапов (чтение, запись,
    удаление). Отсекаем имена с разделителями и «..», отвечая 404 — как на
    отсутствующий бэкап, чтобы не подсказывать, что файл существует.
    """
    if (
        not filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or Path(filename).name != filename
    ):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Бэкап не найден")
    # Второй рубеж — уже разрешённый путь: имя без разделителей может быть
    # симлинком (или junction) на файл вне каталога бэкапов.
    root = BACKUPS_DIR.resolve()
    try:
        (root / filename).resolve().relative_to(root)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Бэкап не найден"
        ) from None
    return BACKUPS_DIR / filename


def _write_backup_meta(filename: str, meta: dict) -> None:
    """Сохраняет JSON-метаданные рядом с бэкапом."""
    meta_path = BACKUPS_DIR / f"{filename}.json"
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def _read_backup_meta(filename: str) -> dict | None:
    """Читает JSON-метаданные бэкапа, если они есть."""
    meta_path = BACKUPS_DIR / f"{filename}.json"
    if meta_path.exists():
        try:
            return json.loads(meta_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
    return None


def _delete_backup_file(filename: str) -> None:
    """Удаляет файл бэкапа + JSON-метаданные."""
    for ext in ["", ".json"]:
        path = BACKUPS_DIR / f"{filename}{ext}"
        if path.exists():
            path.unlink()


def _iter_backup_files() -> list[Path]:
    return sorted(
        [*BACKUPS_DIR.glob("backup_*.zip"), *BACKUPS_DIR.glob("backup_*.dump")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )


def _build_backup_list_item(path: Path) -> dict:
    meta = _read_backup_meta(path.name)
    return {
        "filename": path.name,
        "db_name": (meta or {}).get("source_db") or _parse_backup_db_name(path.name),
        "size": path.stat().st_size,
        # Единственный источник `created_at`: он же ключ сортировки (строка)
        # и значение точного строкового фильтра (`_backup_matches_filters`),
        # поэтому шкала обязана совпадать с той, из которой фильтр пришёл:
        # фронт шлёт обратно ровно эту строку. Менять вместе с `:1160`.
        "created_at": datetime.fromtimestamp(path.stat().st_mtime, UTC).isoformat(),
        "comment": meta.get("comment", "") if meta else "",
        "backup_type": (meta or {}).get("backup_type") or "manual",
        "format": (meta or {}).get("format") or ("archive-v2" if _is_archive_backup(path) else "database-dump"),
    }


def _collect_backup_items() -> list[dict]:
    return [_build_backup_list_item(path) for path in _iter_backup_files()]


def _contains(value: str, needle: str) -> bool:
    return needle.lower() in value.lower()


def _backup_matches_search(item: dict, search: str) -> bool:
    needle = search.strip().lower()
    if not needle:
        return True
    haystacks = (
        str(item.get("filename", "")),
        str(item.get("db_name", "")),
        str(item.get("comment", "")),
    )
    return any(needle in value.lower() for value in haystacks)


def _backup_matches_filters(
    item: dict,
    *,
    search: str | None = None,
    filename: str | None = None,
    db_name: str | None = None,
    comment: str | None = None,
    backup_type: str | None = None,
    size: int | None = None,
    created_at: str | None = None,
) -> bool:
    if backup_type and str(item.get("backup_type") or "manual") != backup_type:
        return False
    if size is not None and int(item.get("size") or 0) != size:
        return False
    if created_at is not None and str(item.get("created_at") or "") != created_at:
        return False
    if filename and not _contains(str(item.get("filename", "")), filename):
        return False
    if db_name and not _contains(str(item.get("db_name", "")), db_name):
        return False
    if comment and not _contains(str(item.get("comment", "")), comment):
        return False
    return not (search and not _backup_matches_search(item, search))


def _backup_tiebreaker_key(item: dict) -> str:
    """Tiebreaker: имя файла уникально в пределах списка бэкапов."""
    return str(item.get("filename") or "")


def _list_backups_paginated(
    *,
    limit: int,
    offset: int,
    search: str | None = None,
    sort: str | None = None,
    backup_type: str | None = None,
    filename: str | None = None,
    db_name: str | None = None,
    comment: str | None = None,
    size: int | None = None,
    created_at: str | None = None,
) -> tuple[list[dict], int]:
    # Сортировка разбирается до обхода списка: неизвестное поле или
    # направление — 400, а не молчаливый фолбэк на created_at.
    clauses = parse_sort(sort, default=_SORT_DEFAULT)

    items = _collect_backup_items()

    items = [
        item
        for item in items
        if _backup_matches_filters(
            item,
            search=search,
            filename=filename,
            db_name=db_name,
            comment=comment,
            backup_type=backup_type,
            size=size,
            created_at=created_at,
        )
    ]

    # Приоритеты слева направо, в конце tiebreaker по имени файла: список
    # файлов на диске не имеет стабильного физического порядка, и без
    # tiebreaker строки «мигают» при переходе между страницами.
    items = sort_items(
        items,
        clauses,
        _SORT_KEYS,
        tiebreaker=_backup_tiebreaker_key,
        nulls_last=_SORT_NULLS_LAST_FIELDS,
    )

    total = len(items)
    page = items[offset : offset + limit]
    return page, total


def _backup_column_values(
    *,
    column: str,
    limit: int,
    search: str | None = None,
    filename: str | None = None,
    db_name: str | None = None,
    comment: str | None = None,
    backup_type: str | None = None,
    size: int | None = None,
    created_at: str | None = None,
) -> dict:
    """Справочник значений колонки списка бэкапов под фильтрами списка.

    Источник тот же, что у строк (`_collect_backup_items`), но без пагинации
    и сортировки: они меняют страницу, а не домен. Фильтр самой колонки
    снимается — имя параметра совпадает с полем колонки.
    """
    getter = _COLUMN_VALUES[column]
    filters = {
        "search": search,
        "filename": filename,
        "db_name": db_name,
        "comment": comment,
        "backup_type": backup_type,
        "size": size,
        "created_at": created_at,
    }
    filters[column] = None
    values = [
        getter(item)
        for item in _collect_backup_items()
        if _backup_matches_filters(item, **filters)
    ]
    # «Размер» в поповере сортируется как число, а печатается строкой.
    return column_values.rendered_values_payload(
        values, limit, numeric=column == "size"
    )


class BackupsListResponse(BaseModel):
    items: list[dict]
    total: int
    limit: int
    offset: int


class BackupsColumnValuesResponse(BaseModel):
    """Домен колонки попапера (#540): срез и сколько значений до нарезки."""

    values: list[str]
    total: int
    truncated: bool


def _parse_backup_db_name(filename: str) -> str:
    stem = Path(filename).stem
    parts = stem.split("_")
    if len(parts) >= 4 and parts[0] == "backup":
        return "_".join(parts[1:-2])
    return "unknown"


def _is_archive_backup(path: Path) -> bool:
    return path.suffix.lower() == ".zip"


def _storage_roots() -> dict[str, Path]:
    return {name: Path(getattr(settings, key)) for name, key in BACKUP_STORAGE_DIRS.items()}


def _storage_summary() -> dict[str, dict[str, int]]:
    summary: dict[str, dict] = {}
    for name, root in _storage_roots().items():
        file_count = 0
        total_bytes = 0
        dir_count = 0
        folders: dict[str, dict[str, int | str]] = {}
        if root.exists():
            folders["."] = {"path": ".", "files": 0, "bytes": 0}
            for path in root.rglob("*"):
                if path.is_dir():
                    dir_count += 1
                    rel_dir = path.relative_to(root).as_posix()
                    folders.setdefault(rel_dir, {"path": rel_dir, "files": 0, "bytes": 0})
                    continue
                if path.is_file():
                    rel_parent = path.parent.relative_to(root).as_posix()
                    rel_parent = "." if rel_parent == "." else rel_parent
                    folder = folders.setdefault(rel_parent, {"path": rel_parent, "files": 0, "bytes": 0})
                    size = path.stat().st_size
                    file_count += 1
                    total_bytes += size
                    folder["files"] = int(folder["files"]) + 1
                    folder["bytes"] = int(folder["bytes"]) + size
        summary[name] = {
            "files": file_count,
            "bytes": total_bytes,
            "directories": dir_count,
            "folders": sorted(folders.values(), key=lambda folder: str(folder["path"])),
        }
    return summary


def _collect_storage_files() -> list[tuple[str, Path, Path]]:
    files: list[tuple[str, Path, Path]] = []
    for name, root in _storage_roots().items():
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if path.is_file():
                files.append((name, root, path))
    return files


def _write_storage_dirs_to_zip(zip_file: zipfile.ZipFile, progress: Callable[[int, int, str], None] | None = None) -> None:
    files = _collect_storage_files()
    total = max(len(files), 1)
    for index, (name, root, path) in enumerate(files, start=1):
        zip_file.write(path, Path("data") / name / path.relative_to(root))
        if progress:
            progress(index, total, f"Архивация файлов: {name}/{path.relative_to(root).as_posix()}")


def _csv_export_filename(table_name: str) -> str:
    safe_name = "".join(char if char.isalnum() or char in "_-" else "_" for char in table_name)
    return f"{safe_name or 'table'}.csv"


def _worksheet_title(table_name: str, existing_titles: set[str]) -> str:
    invalid_chars = set('[]:*?/\\')
    title = "".join("_" if char in invalid_chars else char for char in table_name).strip() or "table"
    title = title[:31]
    candidate = title
    counter = 2
    while candidate in existing_titles:
        suffix = f"_{counter}"
        candidate = f"{title[:31 - len(suffix)]}{suffix}"
        counter += 1
    existing_titles.add(candidate)
    return candidate


def _quote_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _export_table_csv(table_name: str, db_name: str | None = None) -> str:
    result = _run_postgres_cmd(
        ["psql", "-c", f"COPY {_quote_identifier(table_name)} TO STDOUT WITH CSV HEADER;"],
        db_name,
    )
    if result.returncode != 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Ошибка CSV-экспорта таблицы {table_name}: {result.stderr}",
        )
    return result.stdout or ""


def _add_csv_to_workbook(workbook: Workbook, table_name: str, csv_data: str, existing_titles: set[str]) -> None:
    sheet = workbook.create_sheet(_worksheet_title(table_name, existing_titles))
    for row in csv.reader(io.StringIO(csv_data)):
        sheet.append(row)

    if sheet.max_column > 0:
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions

        for column_cells in sheet.columns:
            max_len = 0
            column_letter = column_cells[0].column_letter
            for cell in column_cells[:100]:
                max_len = max(max_len, len(str(cell.value or "")))
            sheet.column_dimensions[column_letter].width = min(max(max_len + 2, 10), 48)


def _write_table_exports_to_zip(
    zip_file: zipfile.ZipFile,
    db_name: str,
    progress: Callable[[int, int, str], None] | None = None,
) -> list[dict[str, str]]:
    exports: list[dict[str, str]] = []
    tables = _get_all_tables(db_name)
    workbook = Workbook()
    workbook.remove(workbook.active)
    worksheet_titles: set[str] = set()
    total = max(len(tables), 1)
    for index, table_name in enumerate(tables, start=1):
        filename = _csv_export_filename(table_name)
        archive_path = f"{BACKUP_TABLE_EXPORTS_DIR}/{filename}"
        if progress:
            progress(index, total, f"Экспорт таблицы: {table_name}")
        csv_data = _export_table_csv(table_name, db_name)
        zip_file.writestr(archive_path, csv_data.encode("utf-8-sig"))
        _add_csv_to_workbook(workbook, table_name, csv_data, worksheet_titles)
        exports.append({"table": table_name, "path": archive_path, "format": "csv"})

    if not tables:
        sheet = workbook.create_sheet("README")
        sheet.append(["В базе данных не найдено пользовательских таблиц."])

    workbook_stream = io.BytesIO()
    workbook.save(workbook_stream)
    
    workbook_name = f"{_get_project_name()}_tables.xlsx"
    zip_file.writestr(workbook_name, workbook_stream.getvalue())

    readme = (
        "Этот каталог содержит табличный экспорт для просмотра без восстановления БД.\n"
        f"../{workbook_name} — все таблицы в одном Excel-файле, по листу на таблицу.\n"
        "tables/*.csv — отдельный CSV-файл на каждую таблицу в UTF-8 with BOM для Excel.\n"
        "Основной источник для восстановления системы: database.dump.\n"
        "Файлы приложения лежат в data/..."
    )
    zip_file.writestr("exports/README.txt", readme)
    return exports


def _read_zip_manifest(zip_path: Path) -> dict | None:
    try:
        with zipfile.ZipFile(zip_path, "r") as zip_file, zip_file.open(BACKUP_MANIFEST_NAME) as manifest_file:
            return json.loads(manifest_file.read().decode("utf-8"))
    except (KeyError, OSError, zipfile.BadZipFile, json.JSONDecodeError, UnicodeDecodeError):
        return None


async def _save_upload_file(file: UploadFile, target_path: Path) -> None:
    """Стримит загруженный файл на диск, не блокируя event loop.

    `anyio.open_file` вместо builtin `open`: дамп бэкапа бывает на сотни МБ,
    синхронные `write` внутри `async def` застопорили бы все запросы воркера.
    """
    async with await anyio.open_file(target_path, "wb") as target:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            await target.write(chunk)


def _extract_dump_from_archive(zip_path: Path, target_path: Path) -> None:
    try:
        with zipfile.ZipFile(zip_path, "r") as zip_file, zip_file.open(BACKUP_DUMP_NAME) as dump_file:
            target_path.write_bytes(dump_file.read())
    except (KeyError, OSError, zipfile.BadZipFile) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Архив бэкапа повреждён или не содержит {BACKUP_DUMP_NAME}: {exc}",
        )


def _extract_storage_dirs_from_archive(zip_path: Path, target_root: Path) -> None:
    allowed_prefixes = {f"data/{name}/": name for name in BACKUP_STORAGE_DIRS}
    try:
        with zipfile.ZipFile(zip_path, "r") as zip_file:
            for info in zip_file.infolist():
                if info.is_dir():
                    continue
                normalized = info.filename.replace("\\", "/")
                storage_name = None
                for prefix, name in allowed_prefixes.items():
                    if normalized.startswith(prefix):
                        storage_name = name
                        relative_name = normalized[len(prefix) :]
                        break
                if storage_name is None or not relative_name:
                    continue

                relative_path = Path(relative_name)
                if relative_path.is_absolute() or ".." in relative_path.parts:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Архив содержит небезопасный путь: {info.filename}",
                    )

                destination = target_root / storage_name / relative_path
                destination.parent.mkdir(parents=True, exist_ok=True)
                with zip_file.open(info) as source, open(destination, "wb") as target:
                    shutil.copyfileobj(source, target)
    except zipfile.BadZipFile as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Архив бэкапа повреждён: {exc}",
        )


def _replace_storage_dirs(extracted_root: Path) -> None:
    for name, target_root in _storage_roots().items():
        source_root = extracted_root / name
        target_root.mkdir(parents=True, exist_ok=True)

        for child in target_root.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()

        if not source_root.exists():
            continue
        for child in source_root.iterdir():
            target = target_root / child.name
            if child.is_dir():
                shutil.copytree(child, target)
            else:
                shutil.copy2(child, target)


def _preview_dump_file(dump_path: Path, source_db: str | None = None) -> dict:
    preview_db = f"{_get_project_name()}_preview_{uuid.uuid4().hex[:8]}"
    try:
        create_result = _run_postgres_cmd(["psql", "-c", f'CREATE DATABASE "{preview_db}";'], "postgres")
        if create_result.returncode != 0:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Ошибка создания временной БД: {create_result.stderr}",
            )

        restore_result = _run_postgres_cmd(["pg_restore", str(dump_path)], preview_db)
        if restore_result.returncode not in (0, 1):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"pg_restore ошибка: {restore_result.stderr}",
            )

        tables = _get_all_tables(preview_db)
        stats: dict[str, int] = {}
        for table in tables:
            count_result = _run_postgres_cmd(["psql", "-t", "-A", "-c", f"SELECT COUNT(*) FROM \"{table}\";"], preview_db)
            try:
                stats[table] = int(count_result.stdout.strip())
            except (ValueError, TypeError):
                stats[table] = 0

        return {
            "source_db": source_db or _get_db_name(),
            "backup_timestamp": datetime.fromtimestamp(dump_path.stat().st_mtime, UTC).isoformat(),
            "tables": stats,
            "cached": False,
        }
    finally:
        _run_postgres_cmd(["psql", "-c", f'DROP DATABASE IF EXISTS "{preview_db}" WITH (FORCE);'], "postgres")


def _restore_dump_file(dump_path: Path, db_name: str) -> None:
    _assert_dump_readable(dump_path)

    safe_db_name = db_name.replace("'", "''")
    term_result = _run_postgres_cmd([
        "psql", "-c",
        f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '{safe_db_name}' AND pid <> pg_backend_pid();"
    ], "postgres")
    logger.info("Terminated active connections: %s", term_result.stderr)

    reset_result = _run_postgres_cmd([
        "psql",
        "-v", "ON_ERROR_STOP=1",
        "-c", "DROP SCHEMA IF EXISTS public CASCADE; CREATE SCHEMA public;",
    ], db_name)
    if reset_result.returncode != 0:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Ошибка очистки БД перед restore: {reset_result.stderr}",
        )

    restore_result = _run_postgres_cmd([
        "pg_restore",
        "--no-owner",
        "--no-privileges",
        "--exit-on-error",
        str(dump_path),
    ], db_name)
    if restore_result.returncode != 0:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"pg_restore ошибка: {restore_result.stderr}",
        )


def _assert_dump_readable(dump_path: Path) -> None:
    result = _run_pg_restore_list(dump_path)
    if result.returncode != 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Файл database.dump несовместим с текущей версией pg_restore. "
                "Создайте backup заново после обновления backend-контейнера. "
                f"pg_restore: {result.stderr}"
            ),
        )


def _run_pg_restore_list(dump_path: Path) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["pg_restore", "--list", str(dump_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=300,
        )
    except FileNotFoundError:
        if not _docker_container_available():
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="pg_restore недоступен, Docker fallback недоступен.",
            )
        file_bytes = dump_path.read_bytes()
        result = subprocess.run(
            ["docker", "exec", "-i", settings.POSTGRES_CONTAINER_NAME, "pg_restore", "--list"],
            input=file_bytes,
            capture_output=True,
            text=False,
            check=False,
            timeout=300,
        )
        return subprocess.CompletedProcess(
            args=result.args,
            returncode=result.returncode,
            stdout=result.stdout.decode("utf-8", errors="replace") if result.stdout else "",
            stderr=result.stderr.decode("utf-8", errors="replace") if result.stderr else "",
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Проверка database.dump превысила время ожидания (5 минут).",
        )


def _run_alembic_upgrade() -> None:
    backend_dir = Path(__file__).resolve().parents[2]
    try:
        result = subprocess.run(
            ["alembic", "upgrade", "head"],
            cwd=str(backend_dir),
            capture_output=True,
            text=True,
            check=False,
            timeout=300,
        )
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Alembic недоступен для миграции после restore: {exc}",
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Alembic migration превысила время ожидания (5 минут).",
        )

    if result.returncode != 0:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Alembic migration ошибка: {result.stderr}",
        )


def _set_job_progress(job_id: str, progress: int, stage: str, message: str, **extra) -> None:
    with BACKUP_JOBS_LOCK:
        job = BACKUP_JOBS.get(job_id)
        if not job:
            return
        job.update({
            "progress": max(0, min(100, progress)),
            "stage": stage,
            "message": message,
            "updated_at": datetime.now(UTC).isoformat(),
            **extra,
        })


def _create_backup_archive(job_id: str | None = None, backup_type: str = "manual") -> dict:
    def report(progress: int, stage: str, message: str, **extra) -> None:
        if job_id:
            _set_job_progress(job_id, progress, stage, message, **extra)

    report(5, "preparing", "Подготовка к созданию бэкапа")
    db_name = _get_db_name()
    # Осознанно локальное время контейнера, не UTC-сайт: метка входит в имя
    # файла (`docs/deployment.md` — в проде контейнер TZ=UTC, поэтому имя и
    # так UTC-шное), но имя нигде не сортируется и не фильтруется — ротация
    # и порядок списка идут по mtime. Переход на UTC здесь менял бы имена
    # файлов и ломал бы преемственность с уже созданными бэкапами.
    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")  # noqa: DTZ005
    filename = f"backup_{db_name}_{timestamp}.zip"
    filepath = BACKUPS_DIR / filename
    dump_path = BACKUPS_DIR / f"{filename}.{BACKUP_DUMP_NAME}"

    try:
        report(15, "dumping_database", "Создание database.dump")
        result = _run_postgres_cmd(["pg_dump", "-F", "c", "-f", str(dump_path)], db_name)
        if result.returncode != 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"pg_dump ошибка: {result.stderr}",
            )

        report(30, "analyzing", "Сбор статистики таблиц и файлов")
        meta = _get_current_preview(db_name)
        meta["filename"] = filename
        meta["format"] = "archive-v2"
        meta["comment"] = ""
        meta["backup_type"] = backup_type
        meta["storage"] = _storage_summary()

        with zipfile.ZipFile(filepath, "w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            report(40, "writing_dump", "Добавление database.dump в архив")
            zip_file.write(dump_path, BACKUP_DUMP_NAME)

            def storage_progress(done: int, total: int, message: str) -> None:
                report(45 + int((done / total) * 25), "adding_files", message, files_done=done, files_total=total)

            _write_storage_dirs_to_zip(zip_file, storage_progress)

            def table_progress(done: int, total: int, message: str) -> None:
                report(72 + int((done / total) * 18), "exporting_tables", message, tables_done=done, tables_total=total)

            table_exports = _write_table_exports_to_zip(zip_file, db_name, table_progress)
            meta["table_exports"] = {
                "format": "csv+xlsx",
                "path": BACKUP_TABLE_EXPORTS_DIR,
                "workbook_path": f"{_get_project_name()}_tables.xlsx",
                "tables": table_exports,
            }

            report(95, "writing_manifest", "Запись manifest.json")
            zip_file.writestr(BACKUP_MANIFEST_NAME, json.dumps(meta, ensure_ascii=False, indent=2))

        meta["size"] = filepath.stat().st_size
        _write_backup_meta(filename, meta)
    finally:
        if dump_path.exists():
            dump_path.unlink()

    result = {
        "filename": filename,
        "db_name": db_name,
        "size": filepath.stat().st_size,
        # Та же шкала, что у `:342`: фронт сравнивает это значение и шлёт его
        # обратно фильтром `created_at`.
        "created_at": datetime.now(UTC).isoformat(),
        "comment": "",
    }
    report(100, "completed", "Бэкап готов", result=result)
    return result


def _run_backup_job(job_id: str) -> None:
    try:
        result = _create_backup_archive(job_id)
        _set_job_progress(job_id, 100, "completed", "Бэкап готов", status="completed", result=result)
    except Exception as exc:
        logger.exception("Backup job failed: %s", job_id)
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        _set_job_progress(job_id, 100, "failed", "Ошибка создания бэкапа", status="failed", error=detail)


@router.get("/current-preview")
async def current_preview() -> dict:
    """Мгновенный анализ текущей БД (без restore)."""
    return _get_current_preview()


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_backup() -> dict:
    """Создать архивный бэкап текущей БД и файловых storage."""
    return _create_backup_archive()


@router.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
async def start_backup_job() -> dict:
    """Запустить создание бэкапа в фоне и вернуть job_id для polling."""
    job_id = uuid.uuid4().hex
    now = datetime.now(UTC).isoformat()
    with BACKUP_JOBS_LOCK:
        BACKUP_JOBS[job_id] = {
            "job_id": job_id,
            "status": "running",
            "stage": "queued",
            "message": "Задача поставлена в очередь",
            "progress": 0,
            "created_at": now,
            "updated_at": now,
            "result": None,
            "error": None,
        }
    thread = threading.Thread(target=_run_backup_job, args=(job_id,), daemon=True)
    thread.start()
    return BACKUP_JOBS[job_id]


@router.get("/jobs/{job_id}")
async def get_backup_job(job_id: str) -> dict:
    with BACKUP_JOBS_LOCK:
        job = BACKUP_JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Задача бэкапа не найдена")
        return dict(job)


def _read_config_json() -> dict:
    config_path = BACKUPS_DIR / "config.json"
    default_config = {"auto_enabled": False, "time_of_day": "23:00"}
    if not config_path.exists():
        return default_config
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return {
            "auto_enabled": bool(data.get("auto_enabled", False)),
            "time_of_day": str(data.get("time_of_day", "23:00"))
        }
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        # Битый или нечитаемый config.json — отдаём дефолт: расписанием
        # управляет человек, падать из-за него API не должен. Узкий набор
        # вместо `except Exception` — кодировка и I/O покрыты, ошибки кода
        # (например, AttributeError) больше не прячутся.
        return default_config


def _write_config_json(config: dict) -> None:
    config_path = BACKUPS_DIR / "config.json"
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")


@router.get("/config")
async def get_backup_config() -> dict:
    """Получить текущие настройки автоматического бэкапа и имя БД."""
    config = _read_config_json()
    return {
        "db_name": _get_db_name(),
        "auto_enabled": config["auto_enabled"],
        "time_of_day": config["time_of_day"]
    }


class BackupConfigUpdate(BaseModel):
    auto_enabled: bool
    time_of_day: str  # В формате "HH:MM"


@router.patch("/config")
async def update_backup_config(payload: BackupConfigUpdate) -> dict:
    """Обновить настройки автоматического бэкапа."""
    parts = payload.time_of_day.split(":")
    if len(parts) != 2 or not all(p.isdigit() for p in parts) or not (0 <= int(parts[0]) <= 23) or not (0 <= int(parts[1]) <= 59):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Время должно быть в формате HH:MM (от 00:00 до 23:59)",
        )
    
    config = {
        "auto_enabled": payload.auto_enabled,
        "time_of_day": payload.time_of_day
    }
    _write_config_json(config)
    return config


@router.get("", response_model=BackupsListResponse)
async def list_backups(
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    search: str | None = Query(default=None),
    sort: str | None = Query(
        default=None,
        description="Сортировка списком правил field:asc|desc через запятую, например sort=size:desc,filename:asc",
    ),
    backup_type: str | None = Query(default=None),
    filename: str | None = Query(default=None),
    db_name: str | None = Query(default=None),
    comment: str | None = Query(default=None),
    size: int | None = Query(default=None),
    created_at: str | None = Query(default=None),
) -> BackupsListResponse:
    """Список бэкапов с метаданными из JSON (пагинация после сортировки FS-списка)."""
    items, total = _list_backups_paginated(
        limit=limit,
        offset=offset,
        search=search,
        sort=sort,
        backup_type=backup_type,
        filename=filename,
        db_name=db_name,
        comment=comment,
        size=size,
        created_at=created_at,
    )
    return BackupsListResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/column-values", response_model=BackupsColumnValuesResponse)
async def list_backup_column_values(
    column: str = Query(
        description=(
            "Column field: filename | db_name | backup_type | size | created_at | comment"
        )
    ),
    search: str | None = Query(default=None),
    filename: str | None = Query(default=None),
    db_name: str | None = Query(default=None),
    comment: str | None = Query(default=None),
    backup_type: str | None = Query(default=None),
    size: int | None = Query(default=None),
    created_at: str | None = Query(default=None),
    limit: int = Query(default=1000, ge=1, le=1000),
) -> BackupsColumnValuesResponse:
    """Значения колонки попапера по всему списку бэкапов, а не по странице.

    Источник тот же, что у строк: файлы на диске. Пагинация и сортировка
    списка не принимаются — они меняют страницу, а не домен; фильтр самой
    колонки снимается, чтобы список не схлопывался к выбранному значению.
    """
    if column not in BACKUP_COLUMN_VALUE_FIELDS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"колонка {column!r} не отдаёт справочник значений",
        )
    return BackupsColumnValuesResponse(
        **_backup_column_values(
            column=column,
            limit=limit,
            search=search,
            filename=filename,
            db_name=db_name,
            comment=comment,
            backup_type=backup_type,
            size=size,
            created_at=created_at,
        )
    )



@router.get("/{filename}/download")
async def download_backup(filename: str) -> FileResponse:
    """Скачать файл бэкапа."""
    filepath = _backup_file_path(filename)
    if not filepath.exists() or not filepath.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Бэкап не найден")

    meta = _read_backup_meta(filename)
    comment = (meta or {}).get("comment", "").strip()
    download_name = f"[{comment}] {filename}" if comment else filename

    return FileResponse(
        path=str(filepath),
        filename=download_name,
        media_type="application/octet-stream",
    )


@router.patch("/{filename}/comment")
async def update_backup_comment(filename: str, comment: str = Body(..., embed=True)) -> dict:
    """Обновить комментарий к бэкапу."""
    filepath = _backup_file_path(filename)
    if not filepath.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Бэкап не найден")

    meta = _read_backup_meta(filename) or {}
    meta["comment"] = comment
    _write_backup_meta(filename, meta)
    return {"filename": filename, "comment": comment}


@router.delete("/{filename}")
async def delete_backup(filename: str) -> dict:
    """Удалить бэкап + JSON-метаданные."""
    filepath = _backup_file_path(filename)
    if not filepath.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Бэкап не найден")

    _delete_backup_file(filename)
    return {"status": "deleted", "filename": filename}


@router.post("/bulk-delete")
async def bulk_delete(body: dict) -> dict:
    """Массовое удаление выбранных бэкапов."""
    filenames = body.get("filenames", [])
    if not filenames:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Не выбрано ни одного файла")

    deleted = []
    not_found = []
    for filename in filenames:
        filepath = _backup_file_path(filename)
        if filepath.exists():
            _delete_backup_file(filename)
            deleted.append(filename)
        else:
            not_found.append(filename)

    return {"deleted": deleted, "not_found": not_found}


@router.post("/delete-older-than")
async def delete_older_than(body: dict) -> dict:
    """Удалить бэкапы старше указанного количества дней."""
    days = body.get("days")
    if days is None or not isinstance(days, int) or days < 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Некорректное количество дней")

    # Граница и mtime обязаны жить в одной шкале — одиночная правка любой из
    # строк даёт `TypeError: can't compare offset-naive and offset-aware`.
    cutoff = datetime.now(UTC) - timedelta(days=days)
    deleted = []

    for f in _iter_backup_files():
        mtime = datetime.fromtimestamp(f.stat().st_mtime, UTC)
        if mtime < cutoff:
            _delete_backup_file(f.name)
            deleted.append(f.name)

    return {"deleted": deleted, "cutoff": cutoff.isoformat()}


@router.post("/{filename}/preview")
async def preview_backup(filename: str) -> dict:
    """Получить статистику (превью) из существующего бэкапа.
    Сначала ищет JSON-кэш/manifest, если нет — делает restore во временную БД."""
    filepath = _backup_file_path(filename)
    if not filepath.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Бэкап не найден")

    # Пытаемся получить из JSON-кэша
    meta = _read_backup_meta(filename)
    if meta and "tables" in meta:
        return {
            "source_db": meta.get("source_db", _get_db_name()),
            "backup_timestamp": meta.get("backup_timestamp", datetime.fromtimestamp(filepath.stat().st_mtime, UTC).isoformat()),
            "tables": meta["tables"],
            "storage": meta.get("storage"),
            "table_exports": meta.get("table_exports"),
            "cached": True,
        }

    if _is_archive_backup(filepath):
        manifest = _read_zip_manifest(filepath)
        if manifest and "tables" in manifest:
            return {
                "source_db": manifest.get("source_db", _parse_backup_db_name(filename)),
                "backup_timestamp": manifest.get("backup_timestamp", datetime.fromtimestamp(filepath.stat().st_mtime, UTC).isoformat()),
                "tables": manifest["tables"],
                "storage": manifest.get("storage"),
                "table_exports": manifest.get("table_exports"),
                "cached": True,
            }
        with tempfile.TemporaryDirectory() as tmp_dir:
            dump_path = Path(tmp_dir) / BACKUP_DUMP_NAME
            _extract_dump_from_archive(filepath, dump_path)
            return _preview_dump_file(dump_path, _parse_backup_db_name(filename))

    return _preview_dump_file(filepath, _parse_backup_db_name(filename))


@router.post("/upload-preview")
async def upload_preview(file: UploadFile = File(...)) -> dict:
    """Загрузить .dump/.zip файл и получить превью статистики."""
    if not file.filename or not file.filename.lower().endswith((".dump", ".zip")):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Файл должен иметь расширение .dump или .zip"
        )

    suffix = Path(file.filename).suffix.lower()
    tmp_path = BACKUPS_DIR / f"upload_preview_{uuid.uuid4().hex[:8]}{suffix}"
    try:
        await _save_upload_file(file, tmp_path)

        uploaded_db_name = _parse_backup_db_name(file.filename)
        if _is_archive_backup(tmp_path):
            manifest = _read_zip_manifest(tmp_path)
            if manifest and "tables" in manifest:
                return {
                    "source_db": manifest.get("source_db", uploaded_db_name),
                    "backup_timestamp": manifest.get("backup_timestamp", datetime.fromtimestamp(tmp_path.stat().st_mtime, UTC).isoformat()),
                    "tables": manifest["tables"],
                    "storage": manifest.get("storage"),
                    "table_exports": manifest.get("table_exports"),
                    "cached": True,
                }
            with tempfile.TemporaryDirectory() as tmp_dir:
                dump_path = Path(tmp_dir) / BACKUP_DUMP_NAME
                _extract_dump_from_archive(tmp_path, dump_path)
                return _preview_dump_file(dump_path, uploaded_db_name)

        preview = _preview_dump_file(tmp_path, uploaded_db_name)
        if preview["source_db"] == "unknown":
            return {
                **preview,
                "source_db": uploaded_db_name,
            }
        return preview
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


@router.post("/{filename}/restore")
async def restore_backup(filename: str, body: dict) -> dict:
    """Восстановить текущую БД и файлы из выбранного бэкапа."""
    db_name = _get_db_name()

    if body.get("db_name") != db_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Для подтверждения введите точное имя базы данных: {db_name}"
        )

    filepath = _backup_file_path(filename)
    if not filepath.exists():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Бэкап не найден")

    await engine.dispose()

    if _is_archive_backup(filepath):
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            dump_path = tmp_root / BACKUP_DUMP_NAME
            extracted_storage_root = tmp_root / "storage"
            _extract_dump_from_archive(filepath, dump_path)
            _extract_storage_dirs_from_archive(filepath, extracted_storage_root)
            _restore_dump_file(dump_path, db_name)
            _run_alembic_upgrade()
            _replace_storage_dirs(extracted_storage_root)
    else:
        _restore_dump_file(filepath, db_name)
        _run_alembic_upgrade()

    migrate_result = _run_postgres_cmd(["psql", "-c", "SELECT 1"], db_name)
    logger.info("DB ready check: %s", migrate_result.stdout)

    return {"status": "restored", "db_name": db_name, "filename": filename}


@router.post("/upload-restore")
async def upload_restore(file: UploadFile = File(...), confirmed_db_name: str = Form(...)) -> dict:
    """Загрузить .dump/.zip файл и восстановить текущую БД и файлы из него."""
    db_name = _get_db_name()

    if confirmed_db_name != db_name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Для подтверждения введите точное имя базы данных: {db_name}"
        )

    if not file.filename or not file.filename.lower().endswith((".dump", ".zip")):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Файл должен иметь расширение .dump или .zip"
        )

    suffix = Path(file.filename).suffix.lower()
    tmp_filename = f"upload_restore_{uuid.uuid4().hex[:8]}{suffix}"
    tmp_path = BACKUPS_DIR / tmp_filename

    try:
        await _save_upload_file(file, tmp_path)

        await engine.dispose()

        if _is_archive_backup(tmp_path):
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_root = Path(tmp_dir)
                dump_path = tmp_root / BACKUP_DUMP_NAME
                extracted_storage_root = tmp_root / "storage"
                _extract_dump_from_archive(tmp_path, dump_path)
                _extract_storage_dirs_from_archive(tmp_path, extracted_storage_root)
                _restore_dump_file(dump_path, db_name)
                _run_alembic_upgrade()
                _replace_storage_dirs(extracted_storage_root)
        else:
            _restore_dump_file(tmp_path, db_name)
            _run_alembic_upgrade()

        return {"status": "restored", "db_name": db_name, "filename": file.filename}
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
