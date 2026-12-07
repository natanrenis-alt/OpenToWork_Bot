"""Движок БД и сессии (SQLAlchemy 2.0 async): PostgreSQL в проде, SQLite локально.

create_all + сиды каналов выполняются при старте каждого сервиса (бот и
воркер) — идемпотентно, миграции для v1 не нужны (схема создаётся с нуля).
"""
from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy.ext.asyncio import (
    AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine,
)

from .config import SEED_CHANNELS
from .models import Base, Channel

log = logging.getLogger("otw.db")


def make_engine(database_url: str) -> AsyncEngine:
    """Engine по URL. SQLite-путь автоматически получает каталог data/."""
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
    # сиды каналов — только если таблица пуста (админ мог всё удалить намеренно)
    from sqlalchemy import func, select
    async with AsyncSession(engine) as s:
        count = await s.scalar(select(func.count()).select_from(Channel))
        if not count:
            s.add_all([Channel(name=name) for name in SEED_CHANNELS])
            await s.commit()
            log.info("Seed: добавлено %d стартовых каналов парсинга", len(SEED_CHANNELS))


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
