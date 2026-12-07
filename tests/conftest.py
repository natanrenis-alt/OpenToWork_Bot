"""Общие фикстуры: конфиг с SQLite во временной папке + сессия БД."""
from __future__ import annotations

import os
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Config
from app.db import init_db, make_engine, make_session_factory


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Тесты не должны видеть .env песочницы/продакшена."""
    for key in list(os.environ):
        if key.startswith(("BOT_", "ADMIN_", "HIRIFY_", "DATABASE_", "GATE_", "TG_")):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return Config(
        bot_token="1:test",
        admin_bot_token="2:test",
        admin_ids=(8111750343,),
        database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
    )


@pytest_asyncio.fixture
async def engine(cfg):
    eng = make_engine(cfg.database_url)
    await init_db(eng)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest_asyncio.fixture
async def sessions(engine):
    return make_session_factory(engine)


@pytest_asyncio.fixture
async def session(sessions) -> AsyncSession:
    async with sessions() as s:
        yield s
        await s.rollback()
