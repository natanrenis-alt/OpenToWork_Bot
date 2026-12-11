"""v2.1 T7: лидерство планировщиков; v2.2 T3: параметризуемый ключ.

На Railway при деплое старый и новый контейнеры работают одновременно:
оба крутят pump_moderation / instant_loop / schedulers_tick — админ
получает дубли карточек модерации, дайджесты уходят по два раза.
Выбор лидера — PostgreSQL advisory lock на ВЫДЕЛЕННОМ соединении
(AUTOCOMMIT, ключ 727002; 727001 занят init_db в app/db.py). Не-лидер
ждёт своей обычной паузы и на следующей итерации спрашивает снова:
контейнер-победитель определяется за секунды.

v2.2 T3: поллинг ботов защищён ВТОРЫМ экземпляром этого же класса с
ключом POLLING_LOCK_KEY=727003 — ровно один контейнер делает getUpdates
(раньше оба поллили одновременно и боевой бот ловил конфликт 409).
Локи планировщиков и поллинга независимы: не-лидер планировщиков
продолжает отвечать пользователям, пока не заберёт polling-lock.

На не-PostgreSQL (SQLite, тесты) advisory-локов нет: is_leader() всегда
True — единственный экземпляр по определению.
"""
from __future__ import annotations

import contextlib
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

log = logging.getLogger("otw.leader")

# v2.2 T3: ключ лока поллинга — отдельный от планировщиков (727002) и от
# init_db (727001): боты держат его всё время жизни процесса, пока
# поллят Telegram; новый контейнер ждёт освобождения перед start_polling
POLLING_LOCK_KEY = 727003


class Leader:
    """Лидер через pg_try_advisory_lock (только PostgreSQL).

    v2.2 T3: ключ лока задаётся аргументом конструктора — один и тот же
    класс обслуживает и планировщиков (KEY=727002), и поллинг
    (POLLING_LOCK_KEY=727003). Поведение по умолчанию не изменилось.
    """

    KEY = 727002  # 727001 занят в app/db.py (init_db)

    def __init__(self, engine: AsyncEngine, key: int = KEY):
        self._engine = engine
        self._key = key
        self._is_pg = engine.dialect.name == "postgresql"
        self._conn: AsyncConnection | None = None
        self._leader = False

    async def is_leader(self) -> bool:
        """Этот экземпляр — лидер планировщиков?"""
        if not self._is_pg:
            return True
        try:
            if self._leader and self._conn is not None:
                # лидерство уже получено — держим соединение живым:
                # SELECT 1 падает, если соединение умерло (лок при этом
                # теряется сам — уходим в ветку исключения ниже)
                await self._conn.execute(text("SELECT 1"))
                return True
            if self._conn is None:
                self._conn = await self._engine.connect()
                await self._conn.execution_options(
                    isolation_level="AUTOCOMMIT")
            got = bool(await self._conn.scalar(
                text(f"SELECT pg_try_advisory_lock({self._key})")))
            if got and not self._leader:
                log.info("Лидер планировщиков: получен")
            elif not got:
                log.debug("Лидер планировщиков: лок держит другой экземпляр")
            self._leader = got
            return got
        except Exception as e:  # noqa: BLE001 — сбой = потеря лока
            log.warning("Лидер планировщиков: потерян: %s", e)
            if self._conn is not None:
                with contextlib.suppress(Exception):
                    await self._conn.invalidate()
            self._conn = None
            self._leader = False
            return False

    async def close(self) -> None:
        """Отпустить лок и выбросить выделенное соединение.

        Простой close() вернул бы соединение в пул с удерживаемой
        блокировкой; unlock + invalidate выбрасывает DBAPI-соединение
        целиком, лок отпущен заранее.
        """
        if not self._is_pg or self._conn is None:
            return
        try:
            await self._conn.execute(
                text(f"SELECT pg_advisory_unlock({self._key})"))
        except Exception as e:  # noqa: BLE001 — unlock best-effort
            log.warning("Лидер планировщиков: unlock не прошёл: %s", e)
        with contextlib.suppress(Exception):
            await self._conn.invalidate()
        self._conn = None
        self._leader = False
