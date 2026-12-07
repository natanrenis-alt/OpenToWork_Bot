"""Движок БД и сессии (SQLAlchemy 2.0 async): PostgreSQL в проде, SQLite локально.

create_all + сиды каналов выполняются при старте каждого сервиса (бот и
воркер) — идемпотентно, миграции для v1 не нужны (схема создаётся с нуля;
добавление новых колонок к существующим таблицам — точечные ALTER ниже).
"""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine,
)

from .config import SEED_CHANNELS
from .models import Base, Channel

log = logging.getLogger("otw.db")


def normalize_db_url(url: str) -> str:
    """Привести DATABASE_URL к диалекту asyncpg — единственное место правки.

    Railway отдаёт `postgres://` или `postgresql://`, а create_async_engine
    требует `postgresql+asyncpg://` (иначе NoSuchModuleError /
    ModuleNotFoundError: psycopg). Заодно переносим sslmode из query в
    понятный asyncpg параметр ssl (sslmode asyncpg не принимает вовсе).
    """
    for old in ("postgres://", "postgresql://"):
        if url.startswith(old):
            url = "postgresql+asyncpg://" + url[len(old):]
            break
    if not url.startswith("postgresql+asyncpg://"):
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    query: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "sslmode":
            # asyncpg: ssl=False / "require"; verify-* не поддерживаем —
            # требуем шифрование без проверки CA (Railway-прокси достаточно)
            if value != "disable":
                query.append(("ssl", "require"))
        else:
            query.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


def make_engine(database_url: str) -> AsyncEngine:
    """Engine по URL. SQLite-путь автоматически получает каталог data/."""
    database_url = normalize_db_url(database_url)
    if database_url.startswith("sqlite"):
        # sqlite+aiosqlite:///./data/opentowork.db → ./data
        path = database_url.split("///", 1)[-1]
        if path and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        return create_async_engine(database_url, echo=False)
    # PostgreSQL (Railway): пул щадящий, сервис один на процесс
    return create_async_engine(database_url, echo=False, pool_pre_ping=True, pool_size=5, max_overflow=5)


async def init_db(engine: AsyncEngine) -> None:
    """Создать схему и засеять стартовые каналы (идемпотентно)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # точечные миграции для уже существующих баз: create_all не расширяет
        # готовые таблицы. Каждый ALTER идемпотентен через savepoint.
        for stmt in _MIGRATIONS:
            try:
                async with conn.begin_nested():
                    await conn.execute(text(stmt))
            except Exception:  # noqa: BLE001 — колонка уже существует
                log.debug("Миграция пропущена: %s", stmt)
    # сиды каналов — только если таблица пуста (админ мог всё удалить намеренно)
    from sqlalchemy import func, select
    async with AsyncSession(engine) as s:
        count = await s.scalar(select(func.count()).select_from(Channel))
        if not count:
            s.add_all([Channel(name=name) for name in SEED_CHANNELS])
            await s.commit()
            log.info("Seed: добавлено %d стартовых каналов парсинга", len(SEED_CHANNELS))


# P0-4: users.banned добавлена после первого релиза схемы
_MIGRATIONS = (
    "ALTER TABLE users ADD COLUMN banned BOOLEAN NOT NULL DEFAULT FALSE",
)


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
