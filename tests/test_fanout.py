"""A3: мгновенная доставка — пользователе-ориентированный цикл instant_delivery_tick.

Замена вакансие-ориентированному фан-ауту: доставка не зависит от клика
админа, переживает рестарт, доохватывает новых кандидатов и ограничена
лимитами за тик и за сутки.
"""
from datetime import datetime

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import SendMessage
from sqlalchemy import select

from app import repo
from app.distribution import instant_delivery_tick
from app.models import Vacancy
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


def _fast_ctx(env):
    """send_delay=0 — тик не спит между карточками."""
    cfg = env.ctx.cfg
    env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "send_delay": 0})
    return env.ctx


async def _mk_candidate(s, uid: int, name: str = "Python Dev"):
    await repo.upsert_user(s, uid, f"u{uid}")
    await repo.set_candidate(s, uid, display_name=f"C{uid}", title=name,
                             about="x", roles=["python"], levels=["senior"],
                             frequency="instant")


async def seed(env):
    """Два instant-кандидата + PENDING-вакансия (решение принимает колбэк)."""
    async with env.sessions() as s:
        await _mk_candidate(s, 42)
        await _mk_candidate(s, 100, "Blocked")
        v = await repo.insert_parsed_vacancy(s, make_pv(external_id="tg:p6/1"))
        await s.commit()
        return v.id


class TestInstantDeliveryTick:
    async def test_delivers_to_new_candidate_already_approved(self, env):
        """Новый кандидат получает уже одобренную вакансию (главный баг A3)."""
        vid = await seed(env)
        async with env.sessions() as s:
            await repo.decide_vacancy(s, vid, True, 1)
            # кандидат появился ПОСЛЕ одобрения вакансии
            await _mk_candidate(s, 77, "New")
            await s.commit()
        ctx = _fast_ctx(env)
        delivered = await instant_delivery_tick(ctx)
        assert delivered >= 1
        async with env.sessions() as s:
            assert len(await repo.sent_ids(s, 77, [vid])) == 1

    async def test_per_tick_limit(self, env):
        """Не больше INSTANT_MAX_PER_TICK карточек за тик на пользователя."""
        vid = await seed(env)
        async with env.sessions() as s:
            await repo.decide_vacancy(s, vid, True, 1)
            # ещё 4 вакансии того же профиля
            for i in range(4):
                v = await repo.insert_parsed_vacancy(
                    s, make_pv(external_id=f"tg:p6/{10 + i}",
                               title=f"Python Dev {i}"))
                await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
        ctx = _fast_ctx(env)
        first = await instant_delivery_tick(ctx)
        assert first == 6  # 3 пользователю 42 + 3 пользователю 100
        async with env.sessions() as s:
            all_ids = list(await s.scalars(select(Vacancy.id)))
            assert len(await repo.sent_ids(s, 42, all_ids)) == 3
            assert len(await repo.sent_ids(s, 100, all_ids)) == 3

    async def test_per_day_limit(self, env):
        """Не больше INSTANT_MAX_PER_DAY за 24 часа (счёт по SentVacancy)."""
        async with env.sessions() as s:
            await _mk_candidate(s, 42)
            # 14 подходящих карточек уже доставлено сегодня
            for i in range(14):
                v = await repo.insert_parsed_vacancy(
                    s, make_pv(external_id=f"tg:d/{i}",
                               title=f"Python Dev {i}"))
                await repo.decide_vacancy(s, v.id, True, 1)
                await repo.add_sent(s, 42, v.id, "instant")
            # ещё одна подходящая, не отправленная
            fresh = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:d/new", title="Brand New Python Job"))
            await repo.decide_vacancy(s, fresh.id, True, 1)
            await s.commit()
        ctx = _fast_ctx(env)
        delivered = await instant_delivery_tick(ctx)
        assert delivered == 1  # дневной лимит 15: одна карточка и стоп
        async with env.sessions() as s:
            cnt = await repo.sent_via_count(s, 42, "instant", datetime(1970, 1, 1))
        assert cnt == 15

    async def test_rerun_does_not_duplicate(self, env):
        """Повторный тик не дублирует доставленное."""
        vid = await seed(env)
        async with env.sessions() as s:
            await repo.decide_vacancy(s, vid, True, 1)
            await s.commit()
        ctx = _fast_ctx(env)
        first = await instant_delivery_tick(ctx)
        second = await instant_delivery_tick(ctx)
        assert (first, second) == (2, 0)
        n_cards = len(tgmock.calls_of(env.main_bot, SendMessage))
        await instant_delivery_tick(ctx)
        assert len(tgmock.calls_of(env.main_bot, SendMessage)) == n_cards

    async def test_hidden_vacancy_not_sent(self, env):
        """Скрытая по репорту вакансия не уходит кандидатам (A2)."""
        vid = await seed(env)
        async with env.sessions() as s:
            await repo.decide_vacancy(s, vid, True, 1)
            v = await repo.get_vacancy(s, vid)
            v.status = "rejected"  # скрыли между одобрением и тиком
            await s.commit()
        ctx = _fast_ctx(env)
        assert await instant_delivery_tick(ctx) == 0
        assert tgmock.calls_of(env.main_bot, SendMessage) == []

    async def test_blocked_user_marked(self, env):
        """Заблокировавший бот помечается blocked и не роняет тик."""
        vid = await seed(env)
        async with env.sessions() as s:
            await repo.decide_vacancy(s, vid, True, 1)
            await s.commit()
        ctx = _fast_ctx(env)
        env.main_bot.session.results[SendMessage] = forbid_for(100)
        delivered = await instant_delivery_tick(ctx)
        assert delivered == 1  # 42 доставлен, 100 — нет
        async with env.sessions() as s:
            assert len(await repo.sent_ids(s, 42, [vid])) == 1
            assert len(await repo.sent_ids(s, 100, [vid])) == 0
            assert (await repo.get_user(s, 100)).blocked is True
            assert (await repo.get_user(s, 42)).blocked is False

    async def test_no_recent_approved_returns_zero(self, env):
        """Нет одобренного за 48 часов — тик молча завершается."""
        assert await instant_delivery_tick(_fast_ctx(env)) == 0


class TestModerationCallback:
    """Колбэк одобрения только ставит статус — доставляет цикл (A3.3)."""

    def _admin_dp(self, env):
        _detach_routers()
        return build_admin_dispatcher(env.ctx)

    async def test_approve_queues_delivery(self, env):
        vid = await seed(env)
        adp = self._admin_dp(env)
        admin = 8111750343
        card = msg("Вакансия Python Dev", admin)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:ok", admin, message=card)))
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"
        statuses = [c.text for c in tgmock.calls_of(env.admin_bot, SendMessage)]
        assert any("Доставка кандидатам начнётся" in t for t in statuses)
        # из колбэка не должно уйти ни одной карточки кандидатам
        assert tgmock.calls_of(env.main_bot, SendMessage) == []

    async def test_reject_flow(self, env):
        """C3.1: отклонение — сначала причины, затем reject с note."""
        vid = await seed(env)
        adp = self._admin_dp(env)
        admin = 8111750343
        card = msg("Вакансия Python Dev", admin)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:no", admin, message=card)))
        async with env.sessions() as s:
            # ещё pending: ждём выбор причины
            assert (await repo.get_vacancy(s, vid)).status == "pending"
        await adp.feed_update(env.admin_bot, upd(
            2, callback_query=cbq(f"modr:{vid}:dup", admin, message=card)))
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "rejected"
            assert v.rejection_note == "Дубликат"
        assert tgmock.calls_of(env.main_bot, SendMessage) == []
