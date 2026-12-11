"""v2.2 T3: один экземпляр опрашивает Telegram (polling-lock).

Leader параметризован ключом (по умолчанию 727002 — планировщики,
POLLING_LOCK_KEY=727003 — поллинг). acquire_polling_lock ждёт лока
(пауза 2 с, лог не чаще 30 с), прерывается по stop_event; сторож
polling_watchdog раз в 10 с проверяет лок и завершается при потере —
wait_services роняет сервис с кодом 1. На SQLite is_leader() всегда
True, ожидание не блокирует старт.
"""
import asyncio

import pytest

from app import runner
from app.leader import POLLING_LOCK_KEY, Leader


class FakeLeader:
    """Лидер по сценарию: answers — очередь ответов, последний повторяется."""

    def __init__(self, answers: list[bool]):
        self.answers = list(answers)
        self.calls = 0
        self.closed = False

    async def is_leader(self) -> bool:
        self.calls += 1
        if len(self.answers) > 1:
            return self.answers.pop(0)
        return self.answers[0]  # последний ответ — «навсегда»

    async def close(self) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _fast_polling(monkeypatch):
    """Секунды → миллисекунды: тесты не ждут по 2–10 с."""
    monkeypatch.setattr(runner, "POLLING_WAIT_SEC", 0.01)
    monkeypatch.setattr(runner, "POLLING_WAIT_LOG_SEC", 0.02)
    monkeypatch.setattr(runner, "POLLING_WATCHDOG_SEC", 0.01)


class TestAcquirePollingLock:
    async def test_waits_until_true(self):
        """False N раз → True: polling не стартует до True (функция
        возвращает управление только после него)."""
        fl = FakeLeader([False, False, False, True])
        stop = asyncio.Event()
        assert await runner.acquire_polling_lock(fl, stop) is True
        assert fl.calls == 4  # три отказа + четвёртая попытка успешна

    async def test_immediate_leader(self):
        """Лок свободен (SQLite) — с первой попытки, без ожидания."""
        fl = FakeLeader([True])
        stop = asyncio.Event()
        assert await runner.acquire_polling_lock(fl, stop) is True
        assert fl.calls == 1

    async def test_stop_event_interrupts_wait(self):
        """SIGTERM во время ожидания — цикл прерывается, возвращается
        False (main завершается штатно, без поллинга)."""
        fl = FakeLeader([False])
        stop = asyncio.Event()

        async def _stop_soon():
            await asyncio.sleep(0.03)
            stop.set()

        asyncio.get_running_loop().create_task(_stop_soon())
        assert await runner.acquire_polling_lock(fl, stop) is False
        # пока лок не отдан, continue спрашивает снова и снова
        assert fl.calls >= 2

    async def test_wait_log_throttled(self, caplog):
        """Лог «Жду polling-lock» — не чаще раза в 30 с (здесь 0.02 с)."""
        fl = FakeLeader([False] * 6 + [True])
        stop = asyncio.Event()
        with caplog.at_level("INFO", logger="otw.runner"):
            await runner.acquire_polling_lock(fl, stop)
        waits = [r for r in caplog.records
                 if "Жду, пока предыдущий экземпляр отпустит" in r.message]
        # шесть отказов с интервалом 0.01 с и троттлом 0.02 с → 2–3 записи,
        # но точно не шесть
        assert 1 <= len(waits) <= 3, f"троттлинг лога сломан: {len(waits)}"


class TestPollingWatchdog:
    async def test_lock_lost_fails_service(self):
        """Сторож потерял лок → задача завершается → wait_services
        возвращает True (сервис падает с кодом 1, Railway перезапускает)."""
        fl = FakeLeader([False])  # первая же проверка — лок забрали
        stop_task = asyncio.get_running_loop().create_task(
            asyncio.Event().wait())
        wd = asyncio.create_task(runner.polling_watchdog(fl))
        try:
            exited = await runner.wait_services([wd], stop_task)
        finally:
            stop_task.cancel()
        assert exited is True

    async def test_lock_kept_watchdog_runs(self):
        """Лок наш — сторож крутится и не завершает сервис."""
        fl = FakeLeader([True, True, True])
        wd = asyncio.create_task(runner.polling_watchdog(fl))
        await asyncio.sleep(0.05)
        assert not wd.done()  # всё ещё сторожит
        wd.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wd


class TestLeaderKey:
    def test_polling_lock_key_constant(self):
        """POLLING_LOCK_KEY=727003 — не пересекается с 727001/727002."""
        assert POLLING_LOCK_KEY == 727003
        assert Leader.KEY == 727002  # поведение по умолчанию не менялось

    def test_default_key_is_727002(self):
        """Leader() без аргументов — прежний ключ планировщиков."""
        import inspect
        sig = inspect.signature(Leader.__init__)
        assert sig.parameters["key"].default == Leader.KEY == 727002

    async def test_two_keys_one_engine(self, tmp_path):
        """Два Leader с разными ключами на одном SQLite-движке — оба
        лидеры (локов нет), друг другу не мешают."""
        from app.db import make_engine
        eng = make_engine(f"sqlite+aiosqlite:///{tmp_path}/two.db")
        try:
            sched = Leader(eng)
            poll = Leader(eng, key=POLLING_LOCK_KEY)
            assert await sched.is_leader() is True
            assert await poll.is_leader() is True
            await sched.close()
            await poll.close()
        finally:
            await eng.dispose()

    def test_runner_uses_polling_leader(self):
        """main создаёт второй Leader с ключом 727003 и вызывает
        acquire_polling_lock до старта поллингов."""
        import inspect
        src = inspect.getsource(runner.main)
        assert "Leader(engine, key=POLLING_LOCK_KEY)" in src
        assert "await acquire_polling_lock(polling_leader, stop)" in src
        # планировщики стартуют ДО ожидания polling-lock
        pump_pos = src.index("create_task(pump_moderation(ctx))")
        lock_pos = src.index("await acquire_polling_lock")
        assert pump_pos < lock_pos
        # polling-lock закрывается в finally до dispose движка
        finally_pos = src.index("finally:")
        close_pos = src.index("await polling_leader.close()")
        dispose_pos = src.rindex("await engine.dispose()")
        assert finally_pos < close_pos < dispose_pos


class TestDocsUpdated:
    def test_leader_docstring_mentions_polling(self):
        """docstring leader.py больше не говорит «поллинг не затрагивается»."""
        import app.leader as leader_mod
        doc = leader_mod.__doc__
        assert "не\nзатрагивается" not in doc
        assert "POLLING_LOCK_KEY=727003" in doc

    def test_readme_polling_lock(self):
        """README описывает polling-lock и сторож, без старой фразы."""
        from pathlib import Path
        readme = (Path(__file__).resolve().parent.parent
                  / "README.md").read_text(encoding="utf-8")
        assert "не затрагивается" not in readme.split("## Контуры")[0]
        assert "727003" in readme
        assert "конфликт 409" in readme.lower()
