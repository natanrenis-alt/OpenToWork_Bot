"""v2.1 T1: временные ошибки Telegram не теряют вакансию навсегда.

Раньше любое исключение из send_vacancy_card, кроме Forbidden, шло в
_INSTANT_FAILS: три минуты флуд-контроля или сетевого сбоя Telegram — и
вакансия помечалась via='failed', больше этому пользователю не доезжая.
Теперь RetryAfter (после 3 попыток в _send) / NetworkError / ServerError /
TimeoutError откатывают бронь и пробрасываются наверх: тик либо ждёт и
завершается (RetryAfter), либо пропускает чат (сеть/5xx/таймаут) —
вакансия доедет следующим тиком. BadRequest и прочие «настоящие» ошибки
остаются неудачами и после 3 подряд пишут via='failed' (регрессия).
"""
import pytest
from aiogram.exceptions import (
    TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter,
)
from aiogram.methods import SendMessage
from sqlalchemy import select

from app import repo
from app.distribution import _INSTANT_FAILS, instant_delivery_tick
from app.models import SentVacancy
from tests import tgmock
from tests.test_repo import make_pv


@pytest.fixture(autouse=True)
def _clean_fails():
    """_INSTANT_FAILS — глобальное состояние модуля: чистим до и после."""
    _INSTANT_FAILS.clear()
    yield
    _INSTANT_FAILS.clear()


@pytest.fixture
def fast_sleep(monkeypatch):
    """Быстрая заглушка asyncio.sleep: без неё _send честно ждал бы
    Retry-After, а тик — паузу после флуд-контроля (секунды на каждый тик)."""
    async def _sleep(_delay, *args, **kwargs):
        return None
    monkeypatch.setattr("app.distribution.asyncio.sleep", _sleep)


async def _mk_candidate(s, uid: int):
    await repo.upsert_user(s, uid, f"u{uid}")
    await repo.set_candidate(s, uid, display_name=f"C{uid}", title="Python Dev",
                             about="x", roles=["python"], levels=["senior"],
                             frequency="instant")


async def _seed(env) -> int:
    """Один instant-кандидат + одна одобренная вакансия под его роли."""
    async with env.sessions() as s:
        await _mk_candidate(s, 42)
        v = await repo.insert_parsed_vacancy(s, make_pv(external_id="tg:t21/1"))
        await repo.decide_vacancy(s, v.id, True, 1)
        await s.commit()
        return v.id


def _raising_bot(exc_factory):
    """Мок-бот, чей SendMessage кидает исключение от exc_factory(method)."""
    def _make(bot, method):
        raise exc_factory(method)
    return tgmock.make_bot("333333:err", results={SendMessage: _make})


async def _run_error_ticks(env, exc_factory, *, ticks: int):
    """Прогнать N тиков с падающим ботом; вернуть бота-«ошибку» для аудита."""
    old_bot = env.ctx.bot
    err_bot = _raising_bot(exc_factory)
    env.ctx.bot = err_bot
    try:
        for _ in range(ticks):
            await instant_delivery_tick(env.ctx)  # тик не поднимает исключение
    finally:
        env.ctx.bot = old_bot
    return err_bot


async def _sent_rows(env) -> list[SentVacancy]:
    async with env.sessions() as s:
        return list(await s.scalars(select(SentVacancy)
                                    .where(SentVacancy.user_id == 42)))


class TestTransientRetries:
    async def test_retry_after_not_failed_and_recovers(self, env, fast_sleep):
        """Флуд-контроль 5 тиков: без via='failed', без _INSTANT_FAILS;
        после снятия ошибки следующий тик доставляет вакансию."""
        await _seed(env)
        await _run_error_ticks(
            env, lambda m: TelegramRetryAfter(
                method=SendMessage(chat_id=42, text="x"), message="",
                retry_after=0),
            ticks=5)

        rows = await _sent_rows(env)
        assert not [r for r in rows if r.via == "failed"]
        assert _INSTANT_FAILS == {}

        # ошибка снялась — вакансия доезжает первым же тиком
        delivered = await instant_delivery_tick(env.ctx)
        assert delivered == 1
        rows = await _sent_rows(env)
        assert [r.via for r in rows] == ["instant"]

    async def test_network_error_not_failed_and_recovers(self, env, fast_sleep):
        """Сетевой сбой 5 тиков: вакансия не теряется, после восстановления
        доставляется; тик просто пропускает чат (continue)."""
        await _seed(env)
        await _run_error_ticks(
            env, lambda m: TelegramNetworkError(method=m, message="boom"),
            ticks=5)

        rows = await _sent_rows(env)
        assert not [r for r in rows if r.via == "failed"]
        assert _INSTANT_FAILS == {}

        delivered = await instant_delivery_tick(env.ctx)
        assert delivered == 1
        assert [r.via for r in await _sent_rows(env)] == ["instant"]

    async def test_bad_request_regression_still_fails(self, env, fast_sleep):
        """Регрессия: BadRequest — «настоящая» ошибка. 3 тика подряд —
        via='failed', вакансия больше не пробуется."""
        await _seed(env)
        await _run_error_ticks(
            env, lambda m: TelegramBadRequest(
                method=m, message="bad request: button data invalid"),
            ticks=3)

        rows = await _sent_rows(env)
        assert [r.via for r in rows] == ["failed"]
        # четвёртый тик не пробует снова
        delivered = await instant_delivery_tick(env.ctx)
        assert delivered == 0
