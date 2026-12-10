"""v2.0 T4: пульс бота — зеркально пульсу воркера (C3).

Тик планировщика бота пишет KV bot_heartbeat в начале каждой минуты;
воркер после своего пульса проверяет его: ключа нет — не алертим,
возраст > BOT_DOWN_MIN минут — алерт «бот не выходит на связь» не чаще
раза в 6 часов (KV bot_down_alerted_at). Алерт уходит через существующий
F4-механизм воркера (Worker._alert → obs.alert_admin, троттлинг по
категории). В админ-статистике — «Бот: последний тик N мин назад» /
«Бот: нет данных».
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from app import repo


class _AlertSpy:
    """v2.0 T4: подмена Worker._alert — без сети, записи вызовов."""

    def __init__(self, w):
        self.calls: list[tuple] = []
        spy = self

        async def fake_alert(category, detail="", tail=""):
            spy.calls.append((category, detail, tail))

        w._alert = fake_alert  # type: ignore[method-assign]


class TestCheckBotAlive:
    async def test_v20_t4_fresh_heartbeat_no_alert(self, cfg, sessions):
        """v2.0 T4: свежий пульс — алерта нет, ключ-троттлинг не создаётся."""
        from worker.main import Worker

        w = Worker(cfg)
        spy = _AlertSpy(w)
        async with sessions() as s:
            await repo.kv_set(s, "bot_heartbeat",
                              datetime.now(timezone.utc).isoformat())
            await s.commit()
        await w._check_bot_alive()
        assert spy.calls == []
        async with sessions() as s:
            assert await repo.kv_get(s, "bot_down_alerted_at") is None
        await w.engine.dispose()  # без ResourceWarning

    async def test_v20_t4_stale_heartbeat_alerts_once(self, cfg, sessions):
        """v2.0 T4: пульс 30 мин назад (BOT_DOWN_MIN=10) — алерт ровно
        один раз; повторный проход в пределах 6 часов молчит."""
        from worker.main import Worker

        w = Worker(cfg)
        spy = _AlertSpy(w)
        old = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
        async with sessions() as s:
            await repo.kv_set(s, "bot_heartbeat", old)
            await s.commit()
        await w._check_bot_alive()
        await w._check_bot_alive()
        assert len(spy.calls) == 1
        category, detail, _tail = spy.calls[0]
        assert category == "бот не выходит на связь"
        assert re.search(r"последний тик \d+ мин назад", detail)
        async with sessions() as s:
            assert await repo.kv_get(s, "bot_down_alerted_at") is not None
        await w.engine.dispose()  # без ResourceWarning

    async def test_v20_t4_no_key_no_alert(self, cfg, sessions):
        """v2.0 T4: ключа нет — бот ещё ни разу не тикнул, алерта нет."""
        from worker.main import Worker

        w = Worker(cfg)
        spy = _AlertSpy(w)
        await w._check_bot_alive()
        assert spy.calls == []
        async with sessions() as s:
            assert await repo.kv_get(s, "bot_down_alerted_at") is None
        await w.engine.dispose()  # без ResourceWarning

    async def test_v20_t4_run_once_calls_check(self, cfg, sessions, monkeypatch):
        """v2.0 T4: run_once вызывает проверку сразу после пульса воркера."""
        from worker.main import Worker

        w = Worker(cfg)
        called: list[bool] = []

        async def fake_check():
            called.append(True)

        monkeypatch.setattr(w, "_check_bot_alive", fake_check)
        stats = await w.run_once()
        assert called == [True]
        assert "channels" in stats
        await w.engine.dispose()  # без ResourceWarning


class TestBotStats:
    async def test_v20_t4_stats_bot_line(self, sessions):
        """v2.0 T4: admin_stats считает bot_min_ago; рендер — строка."""
        from app.handlers.admin import render_stats

        hb = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
        async with sessions() as s:
            await repo.kv_set(s, "bot_heartbeat", hb)
            await s.commit()
        async with sessions() as s:
            stats = await repo.admin_stats(s)
        assert stats["bot_min_ago"] is not None
        assert stats["bot_min_ago"] <= 6
        text = render_stats(stats)
        assert "Бот: последний тик" in text
        assert "мин назад" in text

    async def test_v20_t4_stats_bot_no_data(self, sessions):
        """v2.0 T4: ключа нет — «Бот: нет данных»."""
        from app.handlers.admin import render_stats

        async with sessions() as s:
            stats = await repo.admin_stats(s)
        assert stats["bot_min_ago"] is None
        assert "Бот: нет данных" in render_stats(stats)


class TestSchedulerWritesHeartbeat:
    async def test_v20_t4_tick_writes_heartbeat(self, env):
        """v2.0 T4: тик планировщика пишет bot_heartbeat в начале тика."""
        from app.runner import run_scheduler_tick

        before = datetime.now(timezone.utc) - timedelta(seconds=1)
        await run_scheduler_tick(env.ctx)
        async with env.sessions() as s:
            raw = await repo.kv_get(s, "bot_heartbeat")
        assert raw is not None
        assert datetime.fromisoformat(raw) >= before
