"""F1: изоляция событий (events_isolation) в диспетчерах.

start_polling запускает каждый апдейт отдельной задачей: без изоляции два
быстрых тапа одного пользователя обрабатывались ПАРАЛЛЕЛЬНО — два хендлера
одновременно писали в одну FSM-анкету и в БД (двойные вставки, перезапись
шагов визарда). Теперь у обоих диспетчеров стоит SimpleEventIsolation:
апдейты одного ключа (бот+чат+юзер) сериализуются, разных пользователей
не касаются.
"""
import asyncio

from aiogram import Dispatcher, Router
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation
from aiogram.types import Message

from app.runner import (_detach_routers, build_admin_dispatcher,
                        build_dispatcher)
from tests import tgmock
from tests.tgmock import msg, upd


def _build(isolated: bool) -> tuple[Dispatcher, list[tuple[str, int]]]:
    """Диспетчер с одним хендлером, отмечающим вход/выход обработки.

    isolated=True — с SimpleEventIsolation (как в проде), False — без
    (воспроизведение старого поведения)."""
    events: list[tuple[str, int]] = []
    router = Router()

    @router.message()
    async def _any(m: Message) -> None:
        uid = m.from_user.id
        events.append(("enter", uid))
        await asyncio.sleep(0.05)
        events.append(("exit", uid))

    dp = Dispatcher(storage=MemoryStorage(),
                    events_isolation=SimpleEventIsolation() if isolated else None)
    dp.include_router(router)
    return dp, events


class TestWiring:
    async def test_main_dispatcher_has_isolation(self, env):
        _detach_routers()
        dp = build_dispatcher(env.ctx, None, storage=MemoryStorage())
        assert isinstance(dp.fsm.events_isolation, SimpleEventIsolation)

    async def test_admin_dispatcher_has_isolation(self, env):
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        assert isinstance(adp.fsm.events_isolation, SimpleEventIsolation)


class TestSerialization:
    async def _feed_two_same_user(self, isolated: bool) -> list[tuple[str, int]]:
        dp, events = _build(isolated)
        bot = tgmock.make_bot("999999:iso")
        await asyncio.gather(
            dp.feed_update(bot, upd(1, message=msg("/ping", 42, mid=1))),
            dp.feed_update(bot, upd(2, message=msg("/ping", 42, mid=2))),
        )
        return events

    async def test_same_user_updates_do_not_overlap(self):
        events = await self._feed_two_same_user(isolated=True)
        assert len(events) == 4
        assert events[0][0] == "enter"
        # за первым enter сразу его exit: хендлеры не перекрылись
        assert events[1] == ("exit", events[0][1]), events

    async def test_no_isolation_reproduces_overlap(self):
        """Контрольный: без изоляции тот же сценарий перекрывается
        (защищает предыдущий тест от вырождения в всегда-зелёный)."""
        events = await self._feed_two_same_user(isolated=False)
        assert events[1] == ("enter", events[0][1]), (
            "ожидали параллельную обработку (enter-enter), а вышло последовательно"
        )

    async def test_different_users_still_parallel(self):
        """Изоляция не серилизует разных пользователей: оба хендлера
        успевают войти до чьего-либо выхода."""
        dp, events = _build(isolated=True)
        bot = tgmock.make_bot("999999:iso")
        await asyncio.gather(
            dp.feed_update(bot, upd(1, message=msg("/ping", 42, mid=1))),
            dp.feed_update(bot, upd(2, message=msg("/ping", 100, mid=2))),
        )
        assert len(events) == 4
        assert events[1][0] == "enter", events
