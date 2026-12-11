"""v2.2 T4: HTTP-health бота — GET /health на порту PORT.

_LOOP_BEAT хранит time.monotonic() начала каждой итерации петель
(pump/tick/instant), включая не-лидерские. /health отвечает 200, пока
все петли свежие, и 503, если любая старше 300 с (или ни разу не билась).
PORT не задан — сервер не поднимается. v2.4: healthcheckPath живёт в
railway.json (воркер тоже поднимает /health — app/health.py).
"""
import asyncio
import time
from pathlib import Path

import pytest

from app import runner


@pytest.fixture(autouse=True)
def _own_beats(monkeypatch):
    """Изолируем _LOOP_BEAT от параллельных тестов и возвращаем чистое
    состояние после каждого теста."""
    saved = dict(runner._LOOP_BEAT)
    runner._LOOP_BEAT.clear()
    yield
    runner._LOOP_BEAT.clear()
    runner._LOOP_BEAT.update(saved)


def _fresh_beats():
    """Все три петли только что бились."""
    now = time.monotonic()
    runner._LOOP_BEAT.update({"pump": now, "tick": now, "instant": now})


class TestHealthPayload:
    def test_200_when_fresh(self):
        """Свежие метки всех трёх петель → 200 + статус ok."""
        _fresh_beats()
        status, body = runner.health_payload()
        assert status == 200
        assert body["status"] == "ok"
        assert set(body["loops"]) == {"pump", "tick", "instant"}
        for age in body["loops"].values():
            assert isinstance(age, (int, float))
            assert age >= 0

    def test_503_when_stale(self):
        """Одна петля протухла (> 300 с) → 503."""
        _fresh_beats()
        runner._LOOP_BEAT["pump"] = time.monotonic() - (
            runner.LOOP_STALE_SEC + 1)
        status, body = runner.health_payload()
        assert status == 503
        assert body["status"] == "stale"
        assert body["loops"]["pump"] > runner.LOOP_STALE_SEC

    def test_503_when_never_beat(self):
        """Петля ни разу не билась → 503 (её возраст None)."""
        now = time.monotonic()
    # только две петли бились, instant — нет
        runner._LOOP_BEAT.update({"pump": now, "tick": now})
        status, body = runner.health_payload()
        assert status == 503
        assert body["loops"]["instant"] is None

    def test_boundary_300_is_ok(self):
        """Ровно 300 с — ещё не протухла (условие «больше 300 с»)."""
        now = time.monotonic()
        runner._LOOP_BEAT.update({
            "pump": now - runner.LOOP_STALE_SEC,
            "tick": now, "instant": now})
        status, _ = runner.health_payload()
        assert status == 200


class TestHealthHttp:
    async def test_http_200_and_503(self):
        """Живой HTTP-ответ: 200 при свежих метках, 503 при протухшей."""
        from aiohttp.test_utils import TestClient, TestServer

        app = runner._health_app()
        async with TestClient(TestServer(app)) as cli:
            _fresh_beats()
            resp = await cli.get("/health")
            assert resp.status == 200
            data = await resp.json()
            assert data["status"] == "ok"
            assert set(data["loops"]) == {"pump", "tick", "instant"}

            runner._LOOP_BEAT["instant"] = time.monotonic() - 301
            resp = await cli.get("/health")
            assert resp.status == 503
            data = await resp.json()
            assert data["status"] == "stale"


class TestStartHealthServer:
    async def test_no_port_no_server(self, monkeypatch):
        """PORT не задан — сервер не поднимается (None)."""
        monkeypatch.delenv("PORT", raising=False)
        assert await runner.start_health_server() is None

    async def test_port_starts_server(self, monkeypatch):
        """PORT задан — сервер слушает и отвечает на /health."""
        from aiohttp import ClientSession

        monkeypatch.setenv("PORT", "0")  # 0 = случайный свободный порт
        web_runner = await runner.start_health_server()
        assert web_runner is not None
        try:
            _fresh_beats()
            # вытаскиваем реальный порт из TCPSite
            site = web_runner.addresses[0]
            host, port = site[0], site[1]
            async with ClientSession() as http:
                async with http.get(f"http://{host}:{port}/health") as resp:
                    assert resp.status == 200
                    data = await resp.json()
                    assert data["status"] == "ok"
        finally:
            await web_runner.cleanup()

    async def test_invalid_port_no_server(self, monkeypatch):
        """PORT не число — предупреждение, без сервера."""
        monkeypatch.setenv("PORT", "не-порт")
        assert await runner.start_health_server() is None

    async def test_health_started_before_polling_lock(self):
        """В исходнике main(): health-сервер стартует ДО ожидания
        polling-lock (healthcheck видит процесс, пока тот ждёт лок)."""
        import inspect
        src = inspect.getsource(runner.main)
        health_pos = src.index("start_health_server()")
        lock_pos = src.index("await acquire_polling_lock")
        assert health_pos < lock_pos


class TestLoopsBeat:
    async def test_loops_update_beat_even_when_not_leader(self):
        """Не-лидер тоже бьётся: пульс пишется в начале КАЖДОЙ итерации
        (healthcheck не врёт, пока контейнер ждёт лока)."""
        from types import SimpleNamespace

        class NeverLeader:
            async def is_leader(self) -> bool:
                return False

        ctx = SimpleNamespace(
            cfg=SimpleNamespace(instant_tick_sec=0.01),
            leader=NeverLeader())

        pump = asyncio.create_task(runner.pump_moderation(ctx))
        tick = asyncio.create_task(runner.schedulers_tick(ctx))
        instant = asyncio.create_task(runner.instant_loop(ctx))
        await asyncio.sleep(0.08)
        for t in (pump, tick, instant):
            t.cancel()
        await asyncio.gather(pump, tick, instant,
                             return_exceptions=True)
        # все три петли отметились, и возраст уже измерим
        now = time.monotonic()
        for name in ("pump", "tick", "instant"):
            beat = runner._LOOP_BEAT.get(name)
            assert beat is not None, f"петля {name} не билась"
            assert now - beat < 5


class TestRailwayJson:
    def test_healthcheck_path_present(self):
        """railway.json задаёт healthcheckPath=/health (v2.4 T3): оба
        сервиса, собираемые из этого репо, поднимают GET /health на PORT
        (бот — петли pump/tick/instant, воркер — pass), поэтому путь
        можно держать в config-as-code, а не задавать вручную в UI
        каждого сервиса. До v2.4 воркер не имел HTTP, и путь не задавался
        вовсе (см. старую версию этого теста)."""
        import json
        rj = (Path(__file__).resolve().parent.parent
              / "railway.json").read_text(encoding="utf-8")
        data = json.loads(rj)
        assert data["deploy"]["healthcheckPath"] == "/health"
