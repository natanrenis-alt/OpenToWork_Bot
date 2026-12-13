"""Общие фикстуры: конфиг с SQLite во временной папке + сессия БД."""
from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from sqlalchemy.ext.asyncio import AsyncSession

from app import repo
from app.config import Config
from app.db import init_db, make_engine, make_session_factory
from app.distribution import Ctx
from app.gate import Gate
from app.models import Base
from app.runner import _detach_routers, build_dispatcher
from tests import tgmock


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Тесты не должны видеть .env песочницы/продакшена."""
    for key in list(os.environ):
        if key.startswith(("BOT_", "ADMIN_", "HIRIFY_", "DATABASE_", "GATE_", "TG_")):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    # T6: CI может поднять PostgreSQL и задать TEST_DATABASE_URL — тесты
    # гоняются на том же диалекте, что и прод. Без переменной — как
    # раньше: SQLite во временной папке.
    url = os.getenv("TEST_DATABASE_URL", "").strip()
    return Config(
        bot_token="1:test",
        admin_bot_token="2:test",
        admin_ids=(8111750343,),
        database_url=url or f"sqlite+aiosqlite:///{tmp_path}/test.db",
        # v2.6 T3: по умолчанию внешних чатов-источников НЕТ — общий cfg
        # не должен тянуть сеть в run_once; тесты групп включают их явно
        group_sources=(),
    )


@pytest_asyncio.fixture
async def engine(cfg):
    eng = make_engine(cfg.database_url)
    # T6: изоляция тестов на PostgreSQL — одна БД на весь job, поэтому
    # схему дропаем перед init_db и после теста. Для SQLite это
    # no-op (файл свежий и выбрасывается вместе с tmp_path).
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await init_db(eng)
    try:
        yield eng
    finally:
        async with eng.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await eng.dispose()


@pytest_asyncio.fixture
async def sessions(engine):
    return make_session_factory(engine)


@pytest_asyncio.fixture
async def session(sessions) -> AsyncSession:
    async with sessions() as s:
        yield s
        await s.rollback()


@pytest_asyncio.fixture
async def verified_user(sessions):
    """Обычный пользователь, прошедший гейт/верификацию (для middleware)."""
    async with sessions() as s:
        await repo.upsert_user(s, 42, "u42", "Тест")
        await repo.set_verified(s, 42)
        await s.commit()


@pytest_asyncio.fixture
async def env(cfg, sessions, verified_user):
    """Диспетчер + мок-боты: feed_update без сети, гейт всегда пропускает.

    Троттл (T3) в общей фикстуре выключен: хендлер-тесты скармливают
    одному диспетчеру по 20-30 апдейтов за миллисекунды (симуляция длинных
    диалогов) и упирались бы в окно 15/10с. Сценарии флуда и само
    подключение мидлвари проверяет tests/test_throttle.py своими
    диспетчерами с включённым лимитом.
    """
    cfg = replace(cfg, throttle_events=0)
    main_bot = tgmock.make_bot("111111:main")
    admin_bot = tgmock.make_bot("222222:admin")
    ctx = Ctx(cfg=cfg, sessions=sessions, bot=main_bot, admin_bot=admin_bot)
    gate = Gate("ch", "chat")
    gate.check = _gate_ok  # гейт всегда пропускает (гейт тестируется отдельно)
    _detach_routers()
    dp = build_dispatcher(ctx, gate)
    return SimpleNamespace(dp=dp, ctx=ctx, main_bot=main_bot,
                           admin_bot=admin_bot, sessions=sessions)


async def _gate_ok(bot=None, user_id=None) -> bool:
    return True


async def feed(env, update) -> None:
    await env.dp.feed_update(env.main_bot, update)


async def set_state(env, uid: int, state, data: dict | None = None) -> FSMContext:
    key = StorageKey(chat_id=uid, user_id=uid, bot_id=env.main_bot.id)
    fsm = FSMContext(storage=env.dp.storage, key=key)
    if state is not None:
        await fsm.set_state(state)
    if data:
        await fsm.set_data(data)
    return fsm


async def get_state(env, uid: int):
    key = StorageKey(chat_id=uid, user_id=uid, bot_id=env.main_bot.id)
    return await env.dp.storage.get_state(key)
