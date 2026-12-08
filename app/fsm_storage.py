"""FSM-хранилище в БД: незавершённые анкеты переживают рестарт/деплой.

MemoryStorage терял все состояния при каждом деплое Railway. DbStorage кладёт
state/data в таблицу fsm_records; данные — JSON (ensure_ascii=False), поэтому
байты в FSM класть нельзя — у визарда в FSM лежат только file_id медиа,
байты скачиваются перед записью в БД (см. candidate.py).

Нюанс SQLite: два соединения не пишут одновременно — пока access_middleware
держит открытую транзакцию, запись из отдельной сессии намертво блокируется.
Поэтому во время обработки апдейта FSM-операции едут в транзакции самого
апдейта (bind_session/unbind_session в middleware); вне апдейтов (тесты,
планировщик) хранилище открывает собственную сессию и коммитит само.
"""
from __future__ import annotations

import json
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Mapping

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .models import FsmRecord, utcnow

log = logging.getLogger("otw.fsm")

# сессия транзакции текущего апдейта (ставит access_middleware)
_update_session: ContextVar[AsyncSession | None] = ContextVar(
    "otw_fsm_session", default=None)

_MISSING = object()


def bind_session(session: AsyncSession) -> object:
    """FSM-операции до unbind пойдут в транзакции этого апдейта."""
    return _update_session.set(session)


def unbind_session(token: object) -> None:
    _update_session.reset(token)


class DbStorage(BaseStorage):
    """Хранилище FSM поверх таблицы fsm_records (PG и SQLite одинаково)."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    # ------------------------------------------------------------ ключ

    @staticmethod
    def _key(key: StorageKey) -> str:
        """Строка-ключ строки таблицы: все поля StorageKey через «:»."""
        return ":".join(str(part) for part in (
            key.bot_id, key.chat_id, key.user_id, key.thread_id,
            key.business_connection_id, key.destiny, key.is_guest))

    @staticmethod
    def _state_str(state: Any) -> str | None:
        """State — подкласс str, но приведём к строке явно."""
        return state.state if isinstance(state, State) else state

    # ------------------------------------------------------------ сессия операции

    @asynccontextmanager
    async def _op(self) -> AsyncIterator[AsyncSession]:
        """Сессия операции: транзакция апдейта (если есть) или своя с коммитом.

        В транзакции апдейта коммит НЕ делаем — её закрывает access_middleware.
        """
        bound = _update_session.get()
        if bound is not None:
            yield bound
            return
        async with self._sessions() as s:
            yield s
            await s.commit()

    async def _upsert(self, s: AsyncSession, key: StorageKey, *,
                      state: Any = _MISSING, data: Any = _MISSING) -> None:
        """Переносимо для PG и SQLite: select, затем insert или update."""
        rec = await s.get(FsmRecord, self._key(key))
        if rec is None:
            rec = FsmRecord(key=self._key(key))
            s.add(rec)
        if state is not _MISSING:
            rec.state = self._state_str(state)
        if data is not _MISSING:
            rec.data = json.dumps(data or {}, ensure_ascii=False)
        rec.updated_at = utcnow()
        await s.flush()

    @staticmethod
    def _loads(rec: FsmRecord | None) -> dict[str, Any]:
        if rec is None or not rec.data:
            return {}
        try:
            out = json.loads(rec.data)
        except ValueError:
            log.warning("FSM-запись %s не читается — считаем пустой", rec.key)
            return {}
        return out if isinstance(out, dict) else {}

    # ------------------------------------------------------------ BaseStorage

    async def close(self) -> None:
        """Сессии открываются на операцию — держать нечего."""
        return None

    async def get_state(self, key: StorageKey) -> str | None:
        async with self._op() as s:
            rec = await s.get(FsmRecord, self._key(key))
            return rec.state if rec is not None else None

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        async with self._op() as s:
            rec = await s.get(FsmRecord, self._key(key))
            return self._loads(rec)

    async def set_state(self, key: StorageKey, state: str | None = None) -> None:
        async with self._op() as s:
            await self._upsert(s, key, state=state)

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        async with self._op() as s:
            await self._upsert(s, key, data=dict(data or {}))

    async def update_data(self, key: StorageKey,
                          data: Mapping[str, Any]) -> dict[str, Any]:
        """Обновление в одной транзакции: select → merge → upsert."""
        async with self._op() as s:
            rec = await s.get(FsmRecord, self._key(key))
            merged = self._loads(rec)
            merged.update(data)
            await self._upsert(s, key, data=merged)
            return merged.copy()
