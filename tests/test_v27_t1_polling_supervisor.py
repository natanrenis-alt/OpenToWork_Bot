"""v2.7 T1: супервизор поллинга — предложка переживает 409-войну токенов.

_supervised_polling оборачивает start_polling: падение таски (TelegramConflict
от второго стека на том же токене, сеть, отзыв сессии) — лог, нарастающая
пауза и перезапуск; после POLLING_STABLE_SEC устойчивой работы пауза
сбрасывается; CancelledError пробрасывается всегда; stop завершает супервизор
без нового запуска поллинга. wait_services по-прежнему видит живую таску.
"""
import asyncio

import pytest

from app import runner


class FakeDP:
    """Диспетчер по сценарию: script — исключения падают, числа = «работа».

    Последний элемент повторяется бесконечно (как FakeLeader в тестах v2.2).
    """

    def __init__(self, script: list):
        self.script = list(script)
        self.calls = 0

    async def start_polling(self, bot, handle_signals=False):
        self.calls += 1
        act = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(act, BaseException):
            raise act
        await asyncio.sleep(act)


@pytest.fixture(autouse=True)
def _fast_supervisor(monkeypatch):
    """Секунды → миллисекунды: тесты не ждут пауз перезапуска."""
    monkeypatch.setattr(runner, "POLLING_RESTART_SEC", 0.01)
    monkeypatch.setattr(runner, "POLLING_RESTART_MAX_SEC", 0.02)
    monkeypatch.setattr(runner, "POLLING_STABLE_SEC", 0.0)


class TestSupervisedPolling:
    async def test_restarts_after_conflicts(self):
        """Два 409 подряд → перезапуск обоих, поллинг жив; финальный «долгий»
        запуск не завершает супервизор (wait_services не видит смерть)."""
        dp = FakeDP([RuntimeError("409 Conflict"), RuntimeError("409 Conflict"), 10])
        stop = asyncio.Event()
        task = asyncio.create_task(
            runner._supervised_polling(dp, object(), name="тест", stop=stop))
        await asyncio.sleep(0.15)  # два падения + паузы перезапуска
        assert dp.calls == 3
        assert not task.done()
        stop.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_survives_failure_storm(self):
        """Пять падений кряду → таска жива, пауза упёрлась в потолок,
        но супервизор не сдаётся (не «уступает токен» навсегда)."""
        storm = [RuntimeError("409")] * 5 + [10]
        dp = FakeDP(storm)
        stop = asyncio.Event()
        task = asyncio.create_task(
            runner._supervised_polling(dp, object(), name="тест", stop=stop))
        await asyncio.sleep(0.3)  # 5 падений с нарастающими паузами ≤ 0.02 c
        assert dp.calls == 6
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_stop_before_start_no_polling(self):
        """stop выставлен до старта — супервизор завершается, поллинг не
        запускается ни разу (штатная остановка без лишнего getUpdates)."""
        dp = FakeDP([10])
        stop = asyncio.Event()
        stop.set()
        await asyncio.wait_for(
            runner._supervised_polling(dp, object(), name="тест", stop=stop), 1)
        assert dp.calls == 0

    async def test_cancellederror_propagates(self):
        """Отмена (штатное выключение процесса) проходит сквозь супервизор:
        CancelledError не глотается и не превращается в перезапуск."""
        dp = FakeDP([asyncio.CancelledError()])
        stop = asyncio.Event()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(
                runner._supervised_polling(dp, object(), name="тест", stop=stop),
                1)
        assert dp.calls == 1
