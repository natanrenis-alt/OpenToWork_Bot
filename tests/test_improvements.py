"""Тесты точечных исправлений (P0-1 …)."""
import logging

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import SendMessage

from app import repo, runner, tg_channels
from app.models import utcnow
from app.runner import _detach_routers, build_admin_dispatcher, pump_once
from tests import tgmock
from tests.tgmock import msg, upd
from tests.test_repo import make_pv


class TestCurlCffiTransport:
    """P0-1: curl_cffi импортируется из curl_cffi.requests и реально поднимается."""

    def test_import_path_fixed(self):
        pytest.importorskip("curl_cffi")
        assert tg_channels.HAS_CURL_CFFI is True
        assert tg_channels.CurlAsyncSession is not None

    async def test_open_chooses_curl_transport(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        try:
            assert client._curl is not None
            assert client._httpx is None
        finally:
            await client.close()

    async def test_open_is_idempotent(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        first = client._curl
        await client.open()  # второй вызов не пересоздаёт транспорт
        try:
            assert client._curl is first
        finally:
            await client.close()

    async def test_close_resets_transport(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        await client.close()
        assert client._curl is None and client._httpx is None


# ------------------------------------------------------------------ P0-2

ADMIN = 8111750343


def raise_forbidden(bot, method):
    raise TelegramForbiddenError(method=method,
                                 message="Forbidden: bot was blocked by the user")


def raise_too_long(bot, method):
    raise TelegramBadRequest(method=method,
                             message="Bad Request: message is too long")


@pytest.fixture(autouse=True)
def _reset_runner_state():
    """Изолируем модульные счётчики насоса между тестами."""
    runner._PUMP_FAILS.clear()
    runner._ADMIN_DOWN_LAST_LOG = 0.0
    yield
    runner._PUMP_FAILS.clear()
    runner._ADMIN_DOWN_LAST_LOG = 0.0


async def seed_pending(env, external_id: str) -> int:
    async with env.sessions() as s:
        v = await repo.insert_parsed_vacancy(s, make_pv(external_id=external_id))
        await s.commit()
        return v.id


class TestPumpAdminUnavailable:
    """P0-2: недоступность админ-чата не «сжигает» вакансии."""

    async def test_forbidden_never_burns_vacancies(self, env):
        vid = await seed_pending(env, "tg:imp/f1")
        env.ctx.admin_bot.session.results[SendMessage] = raise_forbidden
        for _ in range(10):
            await pump_once(env.ctx)
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "pending"
            assert v.pushed_at is None
        assert runner._PUMP_FAILS == {}

    async def test_admin_down_log_throttled(self, env, caplog):
        await seed_pending(env, "tg:imp/l1")
        env.ctx.admin_bot.session.results[SendMessage] = raise_forbidden
        with caplog.at_level(logging.ERROR, logger="otw.runner"):
            for _ in range(3):
                await pump_once(env.ctx)
        down = [r for r in caplog.records if "нажать /start" in r.getMessage()]
        assert len(down) == 1  # раз в 10 минут, а не на каждый проход

    async def test_mixed_pass_commits_sent_and_aborts(self, env):
        vid1 = await seed_pending(env, "tg:imp/m1")
        vid2 = await seed_pending(env, "tg:imp/m2")
        calls = {"n": 0}

        def _flaky(bot, method):
            calls["n"] += 1
            if calls["n"] > 1:
                raise TelegramForbiddenError(method=method, message="Forbidden")
            return bot.session._default(bot, method)

        env.ctx.admin_bot.session.results[SendMessage] = _flaky
        await pump_once(env.ctx)
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid1)).pushed_at is not None
            assert (await repo.get_vacancy(s, vid2)).pushed_at is None
        assert runner._PUMP_FAILS.get(vid2) is None

    async def test_chat_not_found_is_global_too(self, env):
        vid = await seed_pending(env, "tg:imp/c1")

        def _no_chat(bot, method):
            raise TelegramBadRequest(method=method,
                                     message="Bad Request: chat not found")

        env.ctx.admin_bot.session.results[SendMessage] = _no_chat
        for _ in range(6):
            await pump_once(env.ctx)
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid)).pushed_at is None

    async def test_card_error_burns_after_five(self, env):
        vid = await seed_pending(env, "tg:imp/t1")
        env.ctx.admin_bot.session.results[SendMessage] = raise_too_long
        for _ in range(4):
            await pump_once(env.ctx)
            async with env.sessions() as s:
                assert (await repo.get_vacancy(s, vid)).pushed_at is None
        await pump_once(env.ctx)  # пятая карточечная неудача подряд
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.pushed_at is not None
            assert v.status == "pending"
        assert runner._PUMP_FAILS == {}


class TestAdminbotRequeue:
    def _admin_dp(self, env):
        _detach_routers()
        return build_admin_dispatcher(env.ctx)

    async def test_start_shows_two_counters(self, env):
        approved = await seed_pending(env, "tg:imp/s1")
        await seed_pending(env, "tg:imp/s2")
        await seed_pending(env, "tg:imp/s3")
        pushed = await seed_pending(env, "tg:imp/s4")
        async with env.sessions() as s:
            await repo.decide_vacancy(s, approved, True, 1)
            (await repo.get_vacancy(s, pushed)).pushed_at = utcnow()
            await s.commit()
        await self._admin_dp(env).feed_update(
            env.admin_bot, upd(1, message=msg("/start", ADMIN)))
        text = tgmock.sent_texts(env.admin_bot)[-1]
        assert "В очереди на отправку: 2" in text
        assert "Всего в статусе pending: 3" in text

    async def test_requeue_returns_vacancies(self, env):
        vid = await seed_pending(env, "tg:imp/r1")
        async with env.sessions() as s:
            (await repo.get_vacancy(s, vid)).pushed_at = utcnow()
            await s.commit()
        runner._PUMP_FAILS[vid] = 3
        await self._admin_dp(env).feed_update(
            env.admin_bot, upd(1, message=msg("/requeue", ADMIN)))
        assert "Возвращено в очередь: 1" in tgmock.sent_texts(env.admin_bot)[-1]
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid)).pushed_at is None
        assert runner._PUMP_FAILS == {}

    async def test_requeue_admin_only(self, env):
        await self._admin_dp(env).feed_update(
            env.admin_bot, upd(1, message=msg("/requeue", 42)))
        assert "Только для администратора" in tgmock.sent_texts(env.admin_bot)[-1]

    async def test_requeue_counts_only_requeued(self, env):
        # одна уже в очереди (pushed_at=NULL), вторая «застряла»
        await seed_pending(env, "tg:imp/q1")
        stuck = await seed_pending(env, "tg:imp/q2")
        async with env.sessions() as s:
            (await repo.get_vacancy(s, stuck)).pushed_at = utcnow()
            await s.commit()
        await self._admin_dp(env).feed_update(
            env.admin_bot, upd(1, message=msg("/requeue", ADMIN)))
        assert "Возвращено в очередь: 1" in tgmock.sent_texts(env.admin_bot)[-1]
