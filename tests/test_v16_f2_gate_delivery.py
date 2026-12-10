"""F2: перепроверка гейта подписки в фоновой доставке.

Гейт проверялся только при клике — отписавшиеся от канала/чата продолжали
получать instant-доставку и дайджесты. Теперь перед отправкой каждому
пользователю фоновой путь переспрашивает гейт:
  - гейт вернул False → карточки не шлём (дайджест: окно не закрываем);
  - гейт вернул None или упал → доставляем как раньше (fail-open, v1.4);
  - ctx.gate=None (тесты/стенды) → проверка выключена.
Клик-путям («Показать ещё» и т.п.) ничего не нужно — там гейт стоит в
access-middleware.
"""
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import SendMessage

from app import repo
from app.distribution import gate_denies, instant_delivery_tick, run_digests
from tests import tgmock
from tests.test_repo import make_pv


class StubGate:
    """Подменный гейт: фиксированный вердикт или исключение."""

    def __init__(self, result: bool | None = True,
                 exc: Exception | None = None) -> None:
        self.result = result
        self.exc = exc
        self.calls: list[int] = []

    async def check(self, bot=None, user_id=None) -> bool | None:
        self.calls.append(user_id)
        if self.exc is not None:
            raise self.exc
        return self.result


def _fast_ctx(env):
    """send_delay=0 — тики не спят между карточками."""
    cfg = env.ctx.cfg
    env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "send_delay": 0})
    return env.ctx


async def _mk_instant_candidate(s, uid: int) -> None:
    await repo.upsert_user(s, uid, f"u{uid}")
    await repo.set_candidate(s, uid, display_name=f"C{uid}", title="Python Dev",
                             about="x", roles=["python"], levels=["senior"],
                             frequency="instant")


async def _mk_daily_candidate(s, uid: int) -> None:
    await repo.upsert_user(s, uid, f"u{uid}")
    await repo.set_candidate(s, uid, display_name=f"C{uid}", title="Python Dev",
                             about="x", roles=["python"], levels=["senior"],
                             frequency="daily")


async def _approved_vacancy(s, ext: str = "tg:f2/1") -> int:
    v = await repo.insert_parsed_vacancy(s, make_pv(external_id=ext))
    await repo.decide_vacancy(s, v.id, True, 1)
    await s.commit()
    return v.id


class TestGateDenies:
    async def test_none_gate_means_deliver(self, env):
        env.ctx.gate = None
        assert await gate_denies(env.ctx, 42) is False

    async def test_false_denies_true_and_none_do_not(self, env):
        env.ctx.gate = StubGate(result=False)
        assert await gate_denies(env.ctx, 42) is True
        env.ctx.gate = StubGate(result=None)  # сбой API → fail-open
        assert await gate_denies(env.ctx, 42) is False
        env.ctx.gate = StubGate(result=True)
        assert await gate_denies(env.ctx, 42) is False


class TestInstantDeliveryGate:
    async def test_unsubscribed_gets_nothing(self, env):
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_instant_candidate(s, 42)
            await _approved_vacancy(s)
        gate = StubGate(result=False)
        ctx.gate = gate
        sent = await instant_delivery_tick(ctx)
        assert sent == 0
        assert tgmock.sent_texts(ctx.bot) == []
        assert gate.calls == [42]

    async def test_subscribed_gets_card(self, env):
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_instant_candidate(s, 42)
            await _approved_vacancy(s)
        ctx.gate = StubGate(result=True)
        sent = await instant_delivery_tick(ctx)
        assert sent == 1
        assert any("Python" in t for t in tgmock.sent_texts(ctx.bot))

    async def test_gate_error_fails_open(self, env):
        """Сбой проверки не «вычёркивает» пользователя: карточка уходит."""
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_instant_candidate(s, 42)
            await _approved_vacancy(s)
        ctx.gate = StubGate(exc=TelegramAPIError(method=SendMessage(
            chat_id=1, text="x"), message="boom"))
        sent = await instant_delivery_tick(ctx)
        assert sent == 1


class TestDigestGate:
    async def test_unsubscribed_no_digest_window_open(self, env):
        """Отписавшемуся дайджест не уходит, окно НЕ закрывается:
        после повторной подписки недоставленное добирается."""
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_daily_candidate(s, 42)
            await _approved_vacancy(s)
        ctx.gate = StubGate(result=False)
        report = await run_digests(ctx)
        assert report["daily"] == 0
        assert tgmock.sent_texts(ctx.bot) == []
        async with ctx.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.last_digest_at is None  # окно открыто

    async def test_subscribed_gets_digest(self, env):
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_daily_candidate(s, 42)
            await _approved_vacancy(s)
        ctx.gate = StubGate(result=True)
        report = await run_digests(ctx)
        assert report["daily"] == 1
        texts_ = tgmock.sent_texts(ctx.bot)
        assert any("Дайджест" in t for t in texts_)
        async with ctx.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.last_digest_at is not None
