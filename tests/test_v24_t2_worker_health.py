"""v2.4 T2: воркер поднимает GET /health на PORT — пульс петли «pass».

Биты пишутся на старте каждой стадии, в каждом канале/фиде и чанками в
паузе между проходами (интервал 15 мин — не «зависание»); health-сервер
стартует в main() ДО worker.start() — healthcheck Railway видит живой
процесс, пока идёт init_db/первый проход.
"""
import asyncio
import inspect
import time

import pytest

from app import health, repo
from worker import main as worker_main
from worker.main import WORKER_LOOP, Worker, _beat


@pytest.fixture(autouse=True)
def _own_beats():
    """Изолируем общий реестр пульсов от параллельных тестов."""
    saved = dict(health._LOOP_BEAT)
    health._LOOP_BEAT.clear()
    yield
    health._LOOP_BEAT.clear()
    health._LOOP_BEAT.update(saved)


class TestWorkerHealthPayload:
    def test_fresh_and_stale(self):
        """Пульс pass свежий → 200; ни разу / протухший → 503."""
        status, body = health.payload((WORKER_LOOP,))
        assert status == 503 and body["loops"][WORKER_LOOP] is None

        _beat()
        status, body = health.payload((WORKER_LOOP,))
        assert status == 200 and body["status"] == "ok"

        health._LOOP_BEAT[WORKER_LOOP] = time.monotonic() - 301
        status, body = health.payload((WORKER_LOOP,))
        assert status == 503 and body["status"] == "stale"


class TestWaitIntervalBeats:
    async def test_beats_during_interval_and_wakes_on_stop(self, cfg, monkeypatch):
        """Пауза между проходами бьётся чанками (интервал не выглядит
        зависанием) и мгновенно просыпается по request_stop (v1.7 T6)."""
        monkeypatch.setattr(worker_main, "HEALTH_BEAT_SEC", 0.01)
        w = Worker(cfg, channel_pause=0)
        task = asyncio.create_task(w._wait_interval())
        await asyncio.sleep(0.06)
        beat = health._LOOP_BEAT.get(WORKER_LOOP)
        assert beat is not None, "пульс в паузе не писался"
        assert time.monotonic() - beat < 1
        w.request_stop()
        await asyncio.wait_for(task, timeout=1)  # проснулась сразу


class TestChannelsPassBeats:
    async def test_beat_per_channel(self, cfg, sessions):
        """channels_pass бьётся в каждом канале — первый проход по 20+
        каналам с пагинацией не даёт 503."""
        w = Worker(cfg, channel_pause=0)

        class FakeChannels:
            async def fetch_posts(self, name, **kwargs):
                return []

        w.channels = FakeChannels()
        async with sessions() as s:
            await repo.add_channel(s, "beat_ch")
            await repo.set_channel_cursor(s, "beat_ch", 1)
            await s.commit()
            await w.channels_pass(s)
        beat = health._LOOP_BEAT.get(WORKER_LOOP)
        assert beat is not None, "пульс в цикле каналов не писался"
        assert time.monotonic() - beat < 5


class TestMainOrder:
    def test_health_server_before_worker_start(self):
        """В main() health-сервер стартует ДО worker.start() — healthcheck
        видит процесс, пока идут init_db/первый проход."""
        src = inspect.getsource(worker_main.main)
        health_pos = src.index("_health.start_server")
        start_pos = src.index("await worker.start()")
        assert health_pos < start_pos

    async def test_start_beats_before_init_db(self):
        """В start() первый бит пишется ДО init_db — /health отвечает 200,
        пока создаётся схема БД."""
        src = inspect.getsource(Worker.start)
        assert src.index("_beat()") < src.index("await init_db")
