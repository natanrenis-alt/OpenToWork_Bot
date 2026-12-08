"""Блок D (v1.1): надёжность — пул соединений, миграции без глушения
ошибок, границы зависимостей и пользователь в Dockerfile, чистка кэша гейта.
"""
from __future__ import annotations

import time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.db import init_db, make_engine
from app.gate import Gate
from app.models import Base, Vacancy


# ---------------------------------------------------------------- D1

class TestDbPool:
    def test_pool_settings_from_config(self, monkeypatch):
        from app.config import Config

        monkeypatch.delenv("DB_POOL_SIZE", raising=False)
        monkeypatch.delenv("DB_MAX_OVERFLOW", raising=False)
        cfg = Config(bot_token="1:t", admin_bot_token="2:t")
        assert cfg.db_pool_size == 10
        assert cfg.db_max_overflow == 20
        monkeypatch.setenv("DB_POOL_SIZE", "25")
        monkeypatch.setenv("DB_MAX_OVERFLOW", "50")
        cfg2 = Config(bot_token="1:t", admin_bot_token="2:t")
        assert (cfg2.db_pool_size, cfg2.db_max_overflow) == (25, 50)

    def test_make_engine_pool_params(self):
        """Пул передаётся в engine (проверяем через атрибуты пула)."""
        eng = make_engine("postgresql+asyncpg://u:p@localhost:5432/x",
                          pool_size=7, max_overflow=11)
        pool = eng.pool
        assert pool.size() == 7
        assert pool._max_overflow == 11  # noqa: SLF001 — иначе не добраться
        assert pool.timeout() == 30
        assert pool._recycle == 1800  # noqa: SLF001 — иначе не добраться

    def test_sqlite_engine_unchanged(self, tmp_path):
        eng = make_engine(f"sqlite+aiosqlite:///{tmp_path}/s.db")
        assert eng.dialect.name == "sqlite"


# ---------------------------------------------------------------- D2

class TestMigrationsNoSwallow:
    async def test_init_db_twice_same_state(self, tmp_path):
        """Двойной прогон init_db на SQLite идемпотентен и без ошибок."""
        url = f"sqlite+aiosqlite:///{tmp_path}/m1.db"
        engine = make_engine(url)
        await init_db(engine)
        async with engine.begin() as conn:
            first = await conn.execute(
                text("SELECT name FROM sqlite_master "
                     "WHERE type IN ('table','index') ORDER BY name"))
            first_set = {row[0] for row in first}
        await init_db(engine)  # повторно — без ошибок и без изменений
        async with engine.begin() as conn:
            second = await conn.execute(
                text("SELECT name FROM sqlite_master "
                     "WHERE type IN ('table','index') ORDER BY name"))
            second_set = {row[0] for row in second}
        assert first_set == second_set
        await engine.dispose()

    async def test_missing_extensions_column_added(self, tmp_path):
        """База без колонки extensions получает её при init_db (D2/D1)."""
        url = f"sqlite+aiosqlite:///{tmp_path}/m2.db"
        engine = create_async_engine(url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text("ALTER TABLE vacancies DROP COLUMN extensions"))
        await engine.dispose()

        engine2 = make_engine(url)
        await init_db(engine2)
        async with AsyncSession(engine2) as s:
            v = await s.get(Vacancy, 1)  # таблица читается — колонка на месте
            assert v is None
        async with engine2.begin() as conn:
            cols = {row[1] for row in await conn.execute(
                text("PRAGMA table_info(vacancies)"))}
        assert "extensions" in cols
        await engine2.dispose()

    async def test_column_metadata_matches_ddl(self, tmp_path):
        """Миграция приводит живую базу к тем же колонкам, что create_all."""
        url = f"sqlite+aiosqlite:///{tmp_path}/m3.db"
        engine = create_async_engine(url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            for stmt in ("ALTER TABLE users DROP COLUMN banned",
                         "ALTER TABLE channels DROP COLUMN fail_count"):
                await conn.execute(text(stmt))
        await engine.dispose()

        engine2 = make_engine(url)
        await init_db(engine2)
        async with engine2.begin() as conn:
            users = {row[1] for row in await conn.execute(
                text("PRAGMA table_info(users)"))}
            channels = {row[1] for row in await conn.execute(
                text("PRAGMA table_info(channels)"))}
        assert "banned" in users
        assert "fail_count" in channels
        await engine2.dispose()


# ---------------------------------------------------------------- D3

class TestDepsAndDocker:
    def test_requirements_ranges(self):
        """D3: зависимости — совместимые диапазоны, а не открытые >=."""
        from pathlib import Path

        req = (Path(__file__).resolve().parent.parent
               / "requirements.txt").read_text()
        expected = {
            "aiogram": (">=3.31,<4", "aiogram>=3.31,<4"),
            "sqlalchemy": (">=2.0,<2.1",
                           "sqlalchemy[asyncio]>=2.0,<2.1"),
            "aiosqlite": (">=0.20,<1", "aiosqlite>=0.20,<1"),
            "asyncpg": (">=0.29,<1", "asyncpg>=0.29,<1"),
            "httpx": (">=0.27,<1", "httpx>=0.27,<1"),
            "curl_cffi": (">=0.14,<1", "curl_cffi>=0.14,<1"),
            "python-dotenv": (">=1.0,<2", "python-dotenv>=1.0,<2"),
        }
        lines = {ln.strip().split(">=")[0].split("[")[0]: ln.strip()
                 for ln in req.splitlines() if ln.strip()}
        full_lines = {ln.strip() for ln in req.splitlines() if ln.strip()}
        for pkg, (rng, full) in expected.items():
            assert full in full_lines, pkg
            assert lines.get(pkg) == full, pkg
            assert rng in lines[pkg]

    def test_dockerfile_unprivileged_user(self):
        """D3: непривилегированный пользователь app и каталог data/."""
        from pathlib import Path

        df = (Path(__file__).resolve().parent.parent
              / "Dockerfile").read_text()
        assert "RUN useradd -m app" in df
        assert "USER app" in df
        assert "mkdir -p /srv/data" in df
        assert "chown -R app:app /srv" in df


# ---------------------------------------------------------------- D4

class TestGateCacheBounded:
    def _member_bot(self):
        from types import SimpleNamespace

        async def get_chat_member(chat_id, user_id):
            class M:
                status = "member"
            return M()
        return SimpleNamespace(get_chat_member=get_chat_member)

    async def test_cache_capped_after_6000_users(self):
        """D4: после 6000 уникальных user_id просроченные записи чистятся —
        размер словаря не превышает 5001."""
        gate = Gate("ch", "chat", cache_sec=300, neg_cache_sec=10)
        bot = self._member_bot()
        now = time.monotonic()
        # 5500 «давних» записей (старше cache_sec) + 450 свежих — итого 5950
        for uid in range(5500):
            gate._cache[uid] = (now - gate.cache_sec - 1, True)
        for uid in range(5500, 5950):
            gate._cache[uid] = (now, True)
        assert len(gate._cache) == 5950
        # следующий check запускает чистку (размер > 5000)
        await gate.check(bot, 99999)
        assert len(gate._cache) <= 5001
        # просроченные ушли, свежие и новая запись остались
        assert 99999 in gate._cache
        assert 5900 in gate._cache
        assert 10 not in gate._cache

    async def test_small_cache_not_cleaned(self):
        """Меньше 5000 записей — чистка не дёргается, кэш работает."""
        gate = Gate("ch", "chat", cache_sec=300)
        bot = self._member_bot()
        old = time.monotonic() - 1000
        gate._cache[1] = (old, True)
        await gate.check(bot, 2)  # записей меньше 5000 — чистки нет
        assert 1 in gate._cache  # просроченная, но чистка не запускалась
        assert await gate.check(bot, 2) is True  # кэш второго сработал
