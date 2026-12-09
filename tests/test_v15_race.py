"""v1.5: гонка при первом старте — бот и воркер одновременно зовут init_db.

Раньше advisory-лок PostgreSQL покрывал только create_all: сиды каналов и
бэкфилл searchable бежали вне его. На пустой БД оба процесса видели
count=0, оба вставляли одни и те же 20 каналов — один падал на
IntegrityError по channels.name (аналогично сталкивались KV-маркером
бэкфилла searchable). Теперь лок держит всю инициализацию, сиды идут
через INSERT .. ON CONFLICT DO NOTHING, а маркер бэкфилла ловит
IntegrityError и откатывается молча.
"""
from __future__ import annotations

import pytest
from sqlalchemy import delete, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app import db as app_db
from app.config import SEED_CHANNELS
from app.db import make_engine
from app.models import Channel, KV


class TestSeedChannels:
    async def test_seed_stmt_tolerates_existing_rows(self, engine, sessions):
        """Проигравшая сторона гонки: каналы уже вставлены параллельным
        процессом, а наш INSERT выполняется всё равно — ON CONFLICT DO
        NOTHING вместо падения на IntegrityError по channels.name."""
        async with sessions() as s:
            await s.execute(app_db._seed_stmt(engine.dialect.name))
            await s.commit()
            names = set(await s.scalars(select(Channel.name)))
        assert names == set(SEED_CHANNELS)  # ни дублей, ни исключения

    async def test_plain_insert_of_same_rows_fails(self, engine):
        """Санити-контроль: обычный INSERT тех же строк действительно
        конфликтует по channels.name — тест выше проверяет не пустоту."""
        async with AsyncSession(engine) as s:
            with pytest.raises(IntegrityError):
                await s.execute(insert(Channel).values(
                    [{"name": n} for n in SEED_CHANNELS]))
                await s.commit()

    async def test_init_db_twice_no_duplicate_seeds(self, tmp_path):
        """Повторный init_db на той же БД не дублирует сиды и не падает."""
        eng = make_engine(f"sqlite+aiosqlite:///{tmp_path}/twice.db")
        try:
            await app_db.init_db(eng)
            await app_db.init_db(eng)
            async with AsyncSession(eng) as s:
                names = set(await s.scalars(select(Channel.name)))
        finally:
            await eng.dispose()
        assert names == set(SEED_CHANNELS)


class TestBackfillMarker:
    async def test_marker_race_loser_quiet(self, engine, sessions, monkeypatch):
        """Окно гонки за KV-маркер bf_searchable_done: проигравший прочитал
        «маркера нет» до чужого коммита и пытается вставить свой — коммит
        падает IntegrityError по kv.key. v1.5: исключение перехватывается,
        старт не роняется, маркер остаётся ровно один."""
        real_scalar = AsyncSession.scalar

        async def blind_to_marker(self, statement, *args, **kwargs):
            # имитируем снапшот «до чужого коммита»: запрос маркера из KV
            # не видит уже вставленную строку
            try:
                reads_kv = statement.column_descriptions[0]["entity"] is KV
            except (AttributeError, IndexError):
                reads_kv = False
            if reads_kv:
                return None
            return await real_scalar(self, statement, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "scalar", blind_to_marker)
        # откатываем состояние к «маркера нет» (его ставит init_db фикстуры)
        async with sessions() as s:
            await s.execute(delete(KV).where(KV.key == "bf_searchable_done"))
            await s.commit()
        # победитель уже закоммитил маркер
        async with sessions() as winner:
            winner.add(KV(key="bf_searchable_done", value="1"))
            await winner.commit()
        # проигравший не видит его и идёт до собственного коммита
        await app_db.backfill_searchable(engine)  # не поднимает исключение
        async with AsyncSession(engine) as s:
            markers = (await s.execute(
                select(KV.value).where(KV.key == "bf_searchable_done"))).all()
        assert len(markers) == 1
