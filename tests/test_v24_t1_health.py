"""v2.4 T1: app/health.py — общая механика /health для бота и воркера.

До v2.4 пульсы и aiohttp-сервер жили в app/runner.py и были доступны
только боту. Теперь любой процесс поднимает GET /health на PORT со своим
списком петель: бот — pump/tick/instant (runner.BOT_LOOPS), воркер —
pass. Реестр пульсов один на модуль — тесты v2.2, ходящие к нему через
app.runner, видят те же объекты.
"""
import time

import pytest

from app import health, runner


@pytest.fixture(autouse=True)
def _own_beats():
    """Изолируем общий реестр пульсов от параллельных тестов."""
    saved = dict(health._LOOP_BEAT)
    health._LOOP_BEAT.clear()
    yield
    health._LOOP_BEAT.clear()
    health._LOOP_BEAT.update(saved)


class TestSharedModule:
    def test_runner_shares_beat_registry(self):
        """runner._LOOP_BEAT — тот же объект, что в app/health: биты петель
        бота и воркера живут в одном реестре, тесты v2.2 не расползлись."""
        assert runner._LOOP_BEAT is health._LOOP_BEAT
        assert runner.LOOP_STALE_SEC == health.LOOP_STALE_SEC
        assert runner._beat is health.beat

    def test_payload_custom_loops(self):
        """payload считает возраст любого списка петель (воркер: pass)."""
        status, body = health.payload(("pass",))
        assert status == 503            # ни разу не билась
        assert body["loops"]["pass"] is None

        health.beat("pass")
        status, body = health.payload(("pass",))
        assert status == 200
        assert body["status"] == "ok"
        assert body["loops"]["pass"] >= 0

    def test_payload_stale_custom_loop(self):
        """Протухшая петля pass → 503 (тот же порог, что у бота)."""
        health._LOOP_BEAT["pass"] = time.monotonic() - (
            health.LOOP_STALE_SEC + 1)
        status, body = health.payload(("pass",))
        assert status == 503
        assert body["loops"]["pass"] > health.LOOP_STALE_SEC

    async def test_make_app_custom_loops(self):
        """make_app с произвольным списком петель отвечает на /health."""
        from aiohttp.test_utils import TestClient, TestServer

        app = health.make_app(("pass",))
        async with TestClient(TestServer(app)) as cli:
            health.beat("pass")
            resp = await cli.get("/health")
            assert resp.status == 200
            data = await resp.json()
            assert set(data["loops"]) == {"pass"}

    async def test_start_server_no_port(self, monkeypatch):
        """PORT не задан — сервер не поднимается (общее поведение)."""
        monkeypatch.delenv("PORT", raising=False)
        assert await health.start_server(("pass",)) is None
