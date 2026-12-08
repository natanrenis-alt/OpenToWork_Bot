"""T3: антифлуд — ThrottleMiddleware, скользящее окно на пользователя.

Юнит-тесты вызывают мидлварь напрямую (подмена time.monotonic в модуле
app.throttle), интеграционные — через build_dispatcher, как тесты
хендлеров: убеждаемся, что отброшенный апдейт не доходит до access_middleware
(никакой сессии БД и SendMessage от хендлеров), а callback получает тост.
"""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

from aiogram.methods import AnswerCallbackQuery, SendMessage

from app.throttle import TEXT, ThrottleMiddleware
from tests import tgmock
from tests.tgmock import cbq, msg, upd

USER = 42
ADMIN = 8111750343  # как в фикстуре cfg


def _data(uid: int) -> dict:
    return {"event_from_user": tgmock.tg_user(uid)}


def _handler_into(seen: list):
    async def handler(event, data):
        seen.append(event)
        return "ok"

    return handler


# ------------------------------------------------- юнит: окно и отключение

class TestSlidingWindow:
    async def test_events_over_limit_dropped(self, cfg):
        """4-й апдейт за окно из 3 — отброшен: хендлер не вызывается."""
        mw = ThrottleMiddleware(replace(cfg, throttle_events=3,
                                        throttle_window_sec=10))
        seen: list = []
        h = _handler_into(seen)
        for i in range(3):
            assert await mw(h, msg(f"hi{i}"), _data(USER)) == "ok"
        assert len(seen) == 3
        assert await mw(h, msg("hi3"), _data(USER)) is None
        assert len(seen) == 3

    async def test_window_passes_allows_again(self, cfg, monkeypatch):
        """После окна счётчик обнуляется: апдейт снова проходит."""
        mw = ThrottleMiddleware(replace(cfg, throttle_events=2,
                                        throttle_window_sec=10))
        seen: list = []
        h = _handler_into(seen)
        clock = {"now": 100.0}
        monkeypatch.setattr("app.throttle.time",
                            SimpleNamespace(monotonic=lambda: clock["now"]))
        assert await mw(h, msg("a"), _data(USER)) == "ok"
        assert await mw(h, msg("b"), _data(USER)) == "ok"
        assert await mw(h, msg("c"), _data(USER)) is None  # окно исчерпано
        assert len(seen) == 2
        clock["now"] += 11  # окно прошло
        assert await mw(h, msg("d"), _data(USER)) == "ok"
        assert len(seen) == 3

    async def test_admin_not_limited(self, cfg):
        mw = ThrottleMiddleware(replace(cfg, throttle_events=2,
                                        throttle_window_sec=10))
        seen: list = []
        h = _handler_into(seen)
        for i in range(10):
            assert await mw(h, msg(f"m{i}", ADMIN), _data(ADMIN)) == "ok"
        assert len(seen) == 10

    async def test_no_user_not_limited(self, cfg):
        """Апдейт без event_from_user (channel_post и пр.) — не лимитируем."""
        mw = ThrottleMiddleware(replace(cfg, throttle_events=1,
                                        throttle_window_sec=10))
        seen: list = []
        h = _handler_into(seen)
        for _ in range(5):
            assert await mw(h, msg("x"), {}) == "ok"
        assert len(seen) == 5

    async def test_disabled_by_zero_events(self, cfg):
        mw = ThrottleMiddleware(replace(cfg, throttle_events=0))
        seen: list = []
        h = _handler_into(seen)
        for i in range(50):
            assert await mw(h, msg(f"m{i}"), _data(USER)) == "ok"
        assert len(seen) == 50

    async def test_disabled_by_zero_window(self, cfg):
        mw = ThrottleMiddleware(replace(cfg, throttle_window_sec=0))
        seen: list = []
        h = _handler_into(seen)
        for i in range(50):
            assert await mw(h, msg(f"m{i}"), _data(USER)) == "ok"
        assert len(seen) == 50

    async def test_different_users_independent(self, cfg):
        mw = ThrottleMiddleware(replace(cfg, throttle_events=1,
                                        throttle_window_sec=10))
        seen: list = []
        h = _handler_into(seen)
        assert await mw(h, msg("a", 1), _data(1)) == "ok"
        assert await mw(h, msg("b", 2), _data(2)) == "ok"
        assert await mw(h, msg("c", 1), _data(1)) is None  # окно 1-го юзера
        assert len(seen) == 2


# ------------------------------------------------- юнит: ответы при отказе

class TestDenyAnswers:
    async def test_callback_gets_toast(self, cfg):
        mw = ThrottleMiddleware(replace(cfg, throttle_events=1,
                                        throttle_window_sec=10))
        seen: list = []
        h = _handler_into(seen)
        data = _data(USER)
        assert await mw(h, msg("x"), data) == "ok"
        bot = tgmock.make_bot("111111:main")
        dropped = cbq("menu:whatever").as_(bot)
        assert await mw(h, dropped, data) is None
        assert len(seen) == 1
        answers = [c for c in bot.session.calls
                   if isinstance(c, AnswerCallbackQuery)]
        assert len(answers) == 1 and answers[0].text == TEXT

    async def test_message_text_once_per_window(self, cfg, monkeypatch):
        """1-е отброшенное сообщение окна — ответ текстом, остальные молча."""
        mw = ThrottleMiddleware(replace(cfg, throttle_events=1,
                                        throttle_window_sec=10))
        seen: list = []
        h = _handler_into(seen)
        data = _data(USER)
        clock = {"now": 100.0}
        monkeypatch.setattr("app.throttle.time",
                            SimpleNamespace(monotonic=lambda: clock["now"]))
        assert await mw(h, msg("x"), data) == "ok"
        bot = tgmock.make_bot("111111:main")
        for i in range(3):
            dropped = msg(f"d{i}").as_(bot)
            assert await mw(h, dropped, data) is None
        assert len(seen) == 1
        texts = [c.text for c in bot.session.calls
                 if isinstance(c, SendMessage)]
        assert texts.count(TEXT) == 1  # раз за окно, не три


# ------------------------------------------------- интеграция: диспетчер

class TestDispatcherWiring:
    async def test_dropped_update_never_reaches_handlers(self, cfg, sessions,
                                                         verified_user):
        """Через build_dispatcher: 4-е /menu за окно — ни ответа меню, ни
        сессии БД; throttle сам отвечает «⏳ Не так быстро» один раз."""
        from dataclasses import replace as dc_replace

        from app.distribution import Ctx
        from app.gate import Gate
        from app.runner import _detach_routers, build_dispatcher

        cfg = dc_replace(cfg, throttle_events=3, throttle_window_sec=10)
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")
        ctx = Ctx(cfg=cfg, sessions=sessions, bot=main_bot,
                  admin_bot=admin_bot)
        gate = Gate("ch", "chat")

        async def _ok(**kwargs):
            return True

        gate.check = _ok
        _detach_routers()
        dp = build_dispatcher(ctx, gate)
        for i in range(5):
            await dp.feed_update(main_bot, upd(100 + i, message=msg("/menu", USER)))
        texts = [c.text for c in main_bot.session.calls
                 if isinstance(c, SendMessage)]
        menus = [t for t in texts if "⏳" not in t]
        toasts = [t for t in texts if t == TEXT]
        assert len(menus) == 3        # 3 прошли до хендлеров
        assert len(toasts) == 1       # 1 текстовый отказ за окно (4-й)
        assert len(texts) == 4        # 5-й — молча

    async def test_dropped_callback_answered_via_dispatcher(self, cfg, sessions,
                                                            verified_user):
        """Callback, отброшенный мидлварью, получает AnswerCallbackQuery
        даже если ни один хендлер не матчит его data."""
        from dataclasses import replace as dc_replace

        from app.distribution import Ctx
        from app.gate import Gate
        from app.runner import _detach_routers, build_dispatcher

        cfg = dc_replace(cfg, throttle_events=1, throttle_window_sec=10)
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")
        ctx = Ctx(cfg=cfg, sessions=sessions, bot=main_bot,
                  admin_bot=admin_bot)
        gate = Gate("ch", "chat")

        async def _ok(**kwargs):
            return True

        gate.check = _ok
        _detach_routers()
        dp = build_dispatcher(ctx, gate)
        await dp.feed_update(main_bot, upd(1, message=msg("/menu", USER)))
        await dp.feed_update(main_bot, upd(2, callback_query=cbq("nope:zzz", USER)))
        answers = [c for c in main_bot.session.calls
                   if isinstance(c, AnswerCallbackQuery)]
        assert len(answers) == 1 and answers[0].text == TEXT

    async def test_admin_flood_not_limited_via_dispatcher(self, cfg, sessions):
        from dataclasses import replace as dc_replace

        from app.distribution import Ctx
        from app.gate import Gate
        from app.runner import _detach_routers, build_dispatcher

        cfg = dc_replace(cfg, throttle_events=2, throttle_window_sec=10)
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")
        ctx = Ctx(cfg=cfg, sessions=sessions, bot=main_bot,
                  admin_bot=admin_bot)
        gate = Gate("ch", "chat")

        async def _ok(**kwargs):
            return True

        gate.check = _ok
        _detach_routers()
        dp = build_dispatcher(ctx, gate)
        for i in range(6):
            await dp.feed_update(main_bot, upd(200 + i, message=msg("/menu", ADMIN)))
        texts = [c.text for c in main_bot.session.calls
                 if isinstance(c, SendMessage)]
        assert len(texts) == 6        # админ: каждый апдейт дошёл
