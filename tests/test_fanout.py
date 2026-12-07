"""P0-6: фан-аут устойчив к сбоям и не блокирует колбэк модерации."""
import asyncio

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import EditMessageReplyMarkup, EditMessageText, SendMessage

from app import repo
from app.distribution import fanout_instant
from app.runner import _detach_routers, build_admin_dispatcher
from tests import tgmock
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv


def forbid_for(chat_id: int):
    """Заготовка ответа: чат chat_id «заблокировал бота», остальные — ок."""
    def _make(bot, method):
        if getattr(method, "chat_id", None) == chat_id:
            raise TelegramForbiddenError(method=method,
                                         message="bot was blocked by the user")
        return bot.session._default(bot, method)
    return _make


async def seed(env):
    """Два instant-кандидата + PENDING-вакансия (решение принимает колбэк)."""
    async with env.sessions() as s:
        for uid in (42, 100):
            await repo.upsert_user(s, uid, f"u{uid}")
        await repo.set_candidate(s, 42, display_name="Good", title="Python Dev",
                                 about="x", roles=["python"], levels=["senior"],
                                 frequency="instant")
        await repo.set_candidate(s, 100, display_name="Blocked", title="Python Dev",
                                 about="x", roles=["python"], levels=["senior"],
                                 frequency="instant")
        v = await repo.insert_parsed_vacancy(s, make_pv(external_id="tg:p6/1"))
        await s.commit()
        return v.id


class TestFanoutResilience:
    async def _approve(self, env, vid):
        async with env.sessions() as s:
            await repo.decide_vacancy(s, vid, True, 1)
            await s.commit()

    async def test_one_blocked_chat_does_not_break_others(self, env):
        vid = await seed(env)
        await self._approve(env, vid)
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "send_delay": 0})
        env.main_bot.session.results[SendMessage] = forbid_for(100)
        delivered = await fanout_instant(env.ctx, vid)
        assert delivered == 1  # 42 доставлен, 100 — нет
        async with env.sessions() as s:
            assert len(await repo.sent_ids(s, 42, [vid])) == 1
            assert len(await repo.sent_ids(s, 100, [vid])) == 0
            assert (await repo.get_user(s, 100)).blocked is True
            assert (await repo.get_user(s, 42)).blocked is False

    async def test_rerun_does_not_duplicate(self, env):
        vid = await seed(env)
        await self._approve(env, vid)
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "send_delay": 0})
        first = await fanout_instant(env.ctx, vid)   # оба кандидата подходят
        second = await fanout_instant(env.ctx, vid)  # повторный прогон
        assert (first, second) == (2, 0)
        n_cards = len(tgmock.calls_of(env.main_bot, SendMessage))
        await fanout_instant(env.ctx, vid)
        assert len(tgmock.calls_of(env.main_bot, SendMessage)) == n_cards

    async def test_unknown_vacancy_returns_zero(self, env):
        assert await fanout_instant(env.ctx, 999_999) == 0


class TestModerationInBackground:
    def _admin_dp(self, env):
        _detach_routers()
        return build_admin_dispatcher(env.ctx)

    async def test_approve_answers_fast_and_fans_out_in_background(self, env):
        vid = await seed(env)
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "send_delay": 0})
        adp = self._admin_dp(env)
        admin = 8111750343
        card = msg("Вакансия Python Dev", admin)
        n_before = len(tgmock.calls_of(env.main_bot, SendMessage))
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:ok", admin, message=card)))
        # колбэк завершился, рассылка ещё могла не успеть: главное —
        # кнопки сняты и статус «Одобрено» ушёл отдельным сообщением
        assert tgmock.calls_of(env.admin_bot, EditMessageReplyMarkup)
        statuses = [c.text for c in tgmock.calls_of(env.admin_bot, SendMessage)]
        assert any("рассылка запущена" in t for t in statuses)
        # фоновая задача доставляет карточки обоим кандидатам
        for _ in range(20):
            if len(tgmock.calls_of(env.main_bot, SendMessage)) >= n_before + 2:
                break
            await asyncio.sleep(0.02)
        assert len(tgmock.calls_of(env.main_bot, SendMessage)) == n_before + 2
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"
        # финальный статус с числом доставленных (эдит сообщения-статуса)
        finals: list[EditMessageText] = []
        for _ in range(20):
            finals = [e for e in tgmock.calls_of(env.admin_bot, EditMessageText)
                      if "доставлено" in (e.text or "")]
            if finals:
                break
            await asyncio.sleep(0.02)
        assert finals and "доставлено 2" in finals[-1].text

    async def test_reject_flow(self, env):
        vid = await seed(env)
        adp = self._admin_dp(env)
        admin = 8111750343
        card = msg("Вакансия Python Dev", admin)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:no", admin, message=card)))
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "rejected"
        assert tgmock.calls_of(env.main_bot, SendMessage) == []
