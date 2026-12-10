"""v1.9 T4: GIN-индексы pg_trgm для поиска по подстроке (PostgreSQL).

repo.search_vacancies / _search_ids_stmt ищут через lower(col) LIKE
'%слово%' — на PostgreSQL это полный скан. Миграция создаёт pg_trgm
GIN-индексы по выражению lower(col) (запросы менять не нужно) — только
на PostgreSQL, в savepoint, с мягкой ошибкой. На SQLite блок полностью
пропускается.
"""
import pytest
from sqlalchemy import inspect, text

from app.db import _TRGM_INDEXES, init_db

TRGM_NAMES = {name for name, _, _ in _TRGM_INDEXES}


class TestSqlite:
    async def test_init_db_ok_and_no_trgm_indexes(self, engine):
        """SQLite: init_db (в фикстуре) прошёл, trgm-индексов нет."""
        if engine.dialect.name != "sqlite":
            pytest.skip("блок trgm-индексов — только для PostgreSQL")

        def _index_names(conn) -> set[str]:
            insp = inspect(conn)
            got: set[str] = set()
            for _, table, _ in _TRGM_INDEXES:
                got |= {ix["name"] for ix in insp.get_indexes(table)}
            return got

        async with engine.connect() as conn:
            got = await conn.run_sync(_index_names)
        assert not (got & TRGM_NAMES)


class TestPostgres:
    async def test_all_trgm_indexes_created(self, engine):
        if engine.dialect.name != "postgresql":
            pytest.skip("pg_trgm-индексы создаются только на PostgreSQL")
        async with engine.connect() as conn:
            names = set((await conn.execute(
                text("SELECT indexname FROM pg_indexes"))).scalars())
        assert TRGM_NAMES <= names

    async def test_repeated_init_db_idempotent(self, engine):
        if engine.dialect.name != "postgresql":
            pytest.skip("pg_trgm-индексы создаются только на PostgreSQL")
        await init_db(engine)  # повторный запуск не падает и не дублирует
        async with engine.connect() as conn:
            names = [n for n in (await conn.execute(
                text("SELECT indexname FROM pg_indexes"))).scalars()
                if n in TRGM_NAMES]
        assert len(names) == len(TRGM_NAMES)
