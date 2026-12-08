"""v1.2 (блок J): служебная гигиена — дайджест-догон и чистка kv.

J1 — еженедельный дайджест больше не привязан жёстко к дню недели:
если бот лежал весь день запуска (weekly_weekday), дайджест догоняет
в первый следующий ежедневный тик (маркер weekly_digest_last_day).
J2 — kv больше не растёт бесконечно: дневные счётчики прошлых дней
(search:*, rlike_n:*), флаги с истёкшей датой (paid:*, rlike_notified:*)
и пометки по удалённым строкам (exp_warn:*, chan_alerted:*) вычищаются
раз в сутки — воркером, подстраховка в тике планировщика бота.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app import repo
from app import runner as runner_mod
from app.models import Channel, KV, Vacancy
from worker.main import Worker

MSK = ZoneInfo("Europe/Moscow")
TODAY = "2026-12-08"


def _now(y: int, mo: int, d: int, h: int = 10, mi: int = 30) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=MSK)


# ---------------------------------------------------------------- J1: догон недельного

class TestWeeklyDigestCatchup:
    async def _tick(self, env, monkeypatch, now: datetime) -> list[bool]:
        flags: list[bool] = []

        async def fake_digests(ctx, weekly=True):
            flags.append(weekly)
            return {"daily": 0, "weekly": 0, "leftover": 0}

        monkeypatch.setattr(runner_mod, "run_digests", fake_digests)
        monkeypatch.setattr(runner_mod, "_msk_now", lambda: now)
        report = await runner_mod.run_scheduler_tick(env.ctx)
        assert report is not None
        return flags

    async def test_missed_day_catches_up(self, env, sessions, monkeypatch):
        """Бот лежал весь понедельник: во вторник недельный дайджест догоняет."""
        async with sessions() as s:
            await repo.kv_set(s, "weekly_digest_last_day", "2026-11-24")
            await s.commit()
        flags = await self._tick(env, monkeypatch, _now(2026, 12, 1))  # вторник
        assert flags == [True]
        async with sessions() as s:
            assert await repo.kv_get(s, "weekly_digest_last_day") == "2026-12-01"

    async def test_same_week_no_repeat(self, env, sessions, monkeypatch):
        """Недельный уже прошёл в понедельник: вторник-тик не повторяет его."""
        async with sessions() as s:
            await repo.kv_set(s, "digest_last_day", "2026-11-30")
            await repo.kv_set(s, "weekly_digest_last_day", "2026-11-30")
            await s.commit()
        flags = await self._tick(env, monkeypatch, _now(2026, 12, 1))
        assert flags == [False]
        async with sessions() as s:
            assert await repo.kv_get(s, "weekly_digest_last_day") == "2026-11-30"

    async def test_first_ever_run_sends_weekly(self, env, monkeypatch):
        """Маркера нет (первое обновление): недельный уходит, маркер пишется."""
        flags = await self._tick(env, monkeypatch, _now(2026, 12, 1))
        assert flags == [True]
        async with env.sessions() as s:
            assert await repo.kv_get(s, "weekly_digest_last_day") == "2026-12-01"

    async def test_scheduled_weekday_runs_normally(self, env, sessions,
                                                   monkeypatch):
        """В сам день запуска (понедельник) недельный идёт как обычно."""
        async with sessions() as s:
            await repo.kv_set(s, "weekly_digest_last_day", "2026-11-23")
            await s.commit()
        flags = await self._tick(env, monkeypatch, _now(2026, 11, 30))  # пн
        assert flags == [True]


# ---------------------------------------------------------------- J2: чистка kv

class TestKvCleanup:
    async def _seed(self, s) -> None:
        await repo.kv_set(s, "search:42:2026-12-07", "3")        # прошлый день
        await repo.kv_set(s, f"search:42:{TODAY}", "5")          # сегодня
        await repo.kv_set(s, "rlike_n:42:2026-12-07", "2")       # прошлый день
        await repo.kv_set(s, "rlike_notified:42:77", "1")        # легаси «1»
        await repo.kv_set(s, "rlike_notified:42:78", "2026-11-01")  # старше TTL
        await repo.kv_set(s, "rlike_notified:42:79", "2026-12-07")  # свежий
        await repo.kv_set(s, "paid:cv:42:77", "2026-12-07")      # платил вчера
        await repo.kv_set(s, "paid:cv:42:78", TODAY)             # платил сегодня
        await repo.kv_set(s, "exp_warn:101", "1")                # вакансии нет
        await repo.kv_set(s, "exp_warn:102", "1")                # вакансия есть
        await repo.kv_set(s, "chan_alerted:dead_channel", "1")   # канала нет
        await repo.kv_set(s, "chan_alerted:live", "1")           # канал есть
        await repo.kv_set(s, "digest_last_day", TODAY)           # синглтон
        s.add(Vacancy(id=102, source="channel:t", external_id="t/1"))
        s.add(Channel(name="live"))
        await s.flush()

    async def _keys(self, s) -> set[str]:
        return set(await s.scalars(select(KV.key)))

    async def test_stale_keys_removed(self, session):
        await self._seed(session)
        removed = await repo.cleanup_kv(session, today=TODAY)
        assert removed == 7
        keys = await self._keys(session)
        # живое осталось
        assert {f"search:42:{TODAY}",          # сегодняшние счётчики живы
                "rlike_notified:42:79",        # свежий флаг живёт дальше
                "paid:cv:42:78",               # повтор выгрузки сегодня ещё бесплатен
                "exp_warn:102",                # вакансия жива — предупреждение не повторится
                "chan_alerted:live",           # канал жив
                "digest_last_day",             # синглтоны не трогаем
                } <= keys
        # протухшее удалено
        assert not (keys & {"search:42:2026-12-07", "rlike_n:42:2026-12-07",
                            "rlike_notified:42:77", "rlike_notified:42:78",
                            "paid:cv:42:77", "exp_warn:101",
                            "chan_alerted:dead_channel"})

    async def test_idempotent(self, session):
        await self._seed(session)
        assert await repo.cleanup_kv(session, today=TODAY) == 7
        assert await repo.cleanup_kv(session, today=TODAY) == 0

    async def test_worker_cleanup_pass_invokes_kv_cleanup(self, cfg, session):
        """Основная уборка — воркер: cleanup_pass тоже чистит kv."""
        await self._seed(session)
        w = Worker(cfg, channel_pause=0)
        await w.cleanup_pass(session)
        await session.commit()
        assert "search:42:2026-12-07" not in await self._keys(session)

    async def test_scheduler_tick_insurance_invokes_kv_cleanup(
            self, env, sessions, monkeypatch):
        """Подстраховка в тике бота (12:00 МСК) тоже чистит kv."""
        async with sessions() as s:
            await self._seed(s)
            await s.commit()
        monkeypatch.setattr(runner_mod, "_msk_now",
                            lambda: _now(2026, 12, 8, 12))

        async def fake_digests(ctx, weekly=True):
            return {"daily": 0, "weekly": 0, "leftover": 0}

        monkeypatch.setattr(runner_mod, "run_digests", fake_digests)
        await runner_mod.run_scheduler_tick(env.ctx)
        async with sessions() as s:
            assert "search:42:2026-12-07" not in await self._keys(s)
