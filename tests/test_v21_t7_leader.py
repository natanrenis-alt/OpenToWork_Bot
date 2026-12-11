"""v2.1 T7: лидерство планировщиков — защита от двух одновременных
экземпляров при деплое.

Leader держит pg_try_advisory_lock(727002) на выделенном соединении
(AUTOCOMMIT); 727001 занят init_db. Не-лидер не гоняет
pump_moderation / schedulers_tick / instant_loop. На SQLite
advisory-локов нет: is_leader() всегда True. Тест с PostgreSQL
помечен skipif(not TEST_DATABASE_URL) — как диалект-зависимые тесты
миграций.
"""
import os

import pytest

from app.db import make_engine
from app.leader import Leader


class TestLeaderSqlite:
    async def test_sqlite_always_leader(self, tmp_path):
        """SQLite: локов нет — is_leader() всегда True; close() no-op.
        Движок строится напрямую (не из фикстуры engine), чтобы тест
        оставался валидным и под TEST_DATABASE_URL=postgres."""
        eng = make_engine(f"sqlite+aiosqlite:///{tmp_path}/leader.db")
        try:
            assert eng.dialect.name == "sqlite"
            ld = Leader(eng)
            assert await ld.is_leader() is True
            assert await ld.is_leader() is True  # повторный вызов стабильен
            await ld.close()
            assert await ld.is_leader() is True
        finally:
            await eng.dispose()


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"),
                    reason="нужен PostgreSQL (TEST_DATABASE_URL)")
class TestLeaderPostgres:
    async def test_exclusive_leadership(self, engine):
        """Два Leader на одном движке: первый True, второй False;
        после close() первого второй становится True."""
        assert engine.dialect.name == "postgresql"
        a, b = Leader(engine), Leader(engine)
        try:
            assert await a.is_leader() is True
            # b: свой pg_try_advisory_lock — лок занят соединением a
            assert await b.is_leader() is False
            # a остаётся лидером при повторных опросах
            assert await a.is_leader() is True
            await a.close()
            # лок отпущен (unlock + invalidate) — b забирает лидерство
            assert await b.is_leader() is True
        finally:
            await a.close()
            await b.close()

    async def test_reacquire_after_close(self, engine):
        """close() отпускает лок: новый Leader на том же движке — лидер."""
        assert engine.dialect.name == "postgresql"
        first = Leader(engine)
        assert await first.is_leader() is True
        await first.close()
        second = Leader(engine)
        try:
            assert await second.is_leader() is True
        finally:
            await second.close()
