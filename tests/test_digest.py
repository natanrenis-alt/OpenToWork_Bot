"""P0-5: дайджесты без потерь — approved_at, NOT EXISTS до LIMIT, «Показать ещё»."""
from datetime import datetime, timedelta
from dataclasses import replace
from zoneinfo import ZoneInfo

from aiogram.methods import SendMessage

from app import repo
from app.distribution import run_digests
from app.models import utcnow
from app.runner import run_scheduler_tick
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, upd
from tests.test_repo import make_pv


async def seed_approved(sessions, n: int, prefix="tg:p5") -> list[int]:
    ids = []
    async with sessions() as s:
        for i in range(n):
            v = await repo.insert_parsed_vacancy(s, make_pv(
                external_id=f"{prefix}/{i}"))
            await repo.decide_vacancy(s, v.id, True, 1)
            ids.append(v.id)
        await s.commit()
    return ids


async def make_daily_candidate(sessions, uid=42):
    async with sessions() as s:
        await repo.upsert_user(s, uid, "cand")
        await repo.set_candidate(s, uid, display_name="C", title="Dev",
                                 about="x", roles=["python"],
                                 levels=["senior"], frequency="daily")
        await s.commit()


class TestDigestQueries:
    async def test_window_by_approved_at(self, session):
        """Вакансия опубликована вчера, одобрена вручную сегодня после
        дайджеста — дневной дайджест на завтра обязан её увидеть."""
        await repo.upsert_user(session, 42, "c")
        cand = await repo.set_candidate(session, 42, display_name="C",
                                        title="D", about="x", roles=["python"],
                                        levels=["senior"], frequency="daily")
        v = await repo.insert_parsed_vacancy(session, make_pv(
            external_id="tg:p5/late", posted_days_ago=3))
        await repo.decide_vacancy(session, v.id, True, 1)
        vacs, total = await repo.digest_vacancies(
            session, cand, utcnow() - timedelta(days=1), 10)
        assert total == 1 and vacs[0].id == v.id

    async def test_sent_excluded_before_limit(self, session):
        """12 из 15 уже отправлены: лимит 10 не должен съесть остаток."""
        await repo.upsert_user(session, 42, "c")
        cand = await repo.set_candidate(session, 42, display_name="C",
                                        title="D", about="x", roles=["python"],
                                        levels=["senior"], frequency="daily")
        ids = []
        for i in range(15):
            v = await repo.insert_parsed_vacancy(session, make_pv(
                external_id=f"tg:p5/{i}"))
            await repo.decide_vacancy(session, v.id, True, 1)
            ids.append(v.id)
        for vid in ids[:12]:
            await repo.add_sent(session, 42, vid, "daily")
        vacs, total = await repo.digest_vacancies(
            session, cand, utcnow() - timedelta(days=1), 10)
        assert total == 3
        assert {v.id for v in vacs} == set(ids[12:])

    async def test_pagination_consistent(self, session):
        await repo.upsert_user(session, 42, "c")
        cand = await repo.set_candidate(session, 42, display_name="C",
                                        title="D", about="x", roles=["python"],
                                        levels=["senior"], frequency="daily")
        ids = await _seed_in_session(session, 5)
        page1, total = await repo.digest_vacancies(
            session, cand, utcnow() - timedelta(days=1), 2, offset=0)
        page2, _ = await repo.digest_vacancies(
            session, cand, utcnow() - timedelta(days=1), 2, offset=2)
        page3, _ = await repo.digest_vacancies(
            session, cand, utcnow() - timedelta(days=1), 2, offset=4)
        assert total == 5
        assert [v.id for v in page1 + page2 + page3] == list(reversed(ids))


async def _seed_in_session(session, n: int) -> list[int]:
    ids = []
    for i in range(n):
        v = await repo.insert_parsed_vacancy(session, make_pv(
            external_id=f"tg:p5/{i}"))
        await repo.decide_vacancy(session, v.id, True, 1)
        ids.append(v.id)
    return ids


class TestRunDigests:
    async def test_leftover_sends_more_button_and_keeps_window(self, env):
        await make_daily_candidate(env.sessions)
        ids = await seed_approved(env.sessions, 15)
        env.ctx.cfg = replace(env.ctx.cfg, digest_page_size=10, send_delay=0)
        report = await run_digests(env.ctx, weekly=False)
        assert report["daily"] == 1
        assert report["leftover"] == 5
        # отправлено: заголовок + 10 карточек + кнопка «Показать ещё 5»
        markups = tgmock.sent_markups(env.main_bot)
        more = [m for m in markups if m and "Показать ещё 5" in
                m.inline_keyboard[0][0].text]
        assert more and more[0].inline_keyboard[0][0].callback_data == "dgst:daily"
        # окно дайджеста НЕ сдвинуто (backlog остался)
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.last_digest_at is None
            assert len(await repo.sent_ids(s, 42, ids)) == 10

    async def test_more_button_delivers_rest_and_closes(self, env):
        await make_daily_candidate(env.sessions)
        ids = await seed_approved(env.sessions, 15)
        env.ctx.cfg = replace(env.ctx.cfg, digest_page_size=10, send_delay=0)
        await run_digests(env.ctx, weekly=False)
        n_before = len(tgmock.calls_of(env.main_bot, SendMessage))
        await feed(env, upd(100, callback_query=cbq("dgst:daily", 42)))
        # доставлены оставшиеся 5, окно закрыто
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.last_digest_at is not None
            assert len(await repo.sent_ids(s, 42, ids)) == 15
        assert len(tgmock.calls_of(env.main_bot, SendMessage)) > n_before
        # повторное нажатие не дублирует (нет новых вакансий)
        n_after = len(tgmock.calls_of(env.main_bot, SendMessage))
        await feed(env, upd(101, callback_query=cbq("dgst:daily", 42)))
        assert len(tgmock.calls_of(env.main_bot, SendMessage)) == n_after + 0

    async def test_full_digest_within_limit_closes_window(self, env):
        await make_daily_candidate(env.sessions)
        await seed_approved(env.sessions, 3)
        env.ctx.cfg = replace(env.ctx.cfg, digest_page_size=10, send_delay=0)
        report = await run_digests(env.ctx, weekly=False)
        assert report["leftover"] == 0
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.last_digest_at is not None


class TestSchedulerState:
    """v2.0: детерминированное время тика. Раньше тесты считали «сегодня»
    и текущий час по UTC, а состояние планировщика пишется по дате/часу
    МСК: между 21:00 и 24:00 UTC даты расходятся, а «час позже текущего»
    не существует в 23:xx. Теперь _msk_now подменяется на фиксированные
    сутки 2026-06-15 (понедельник)."""

    FIXED_DAY = "2026-06-15"
    AT_1230 = datetime(2026, 6, 15, 12, 30, tzinfo=ZoneInfo("Europe/Moscow"))
    AT_0830 = datetime(2026, 6, 15, 8, 30, tzinfo=ZoneInfo("Europe/Moscow"))

    async def test_tick_runs_when_due_and_persists_day(self, env, monkeypatch):
        monkeypatch.setattr("app.runner._msk_now", lambda: self.AT_1230)
        env.ctx.cfg = replace(env.ctx.cfg, digest_hour_msk=12, send_delay=0)
        report = await run_scheduler_tick(env.ctx)
        assert report is not None  # дайджесты запущены
        async with env.sessions() as s:
            assert await repo.kv_get(s, "digest_last_day") == self.FIXED_DAY
        # второй тик в тот же день — no-op (рестарт не задваивает)
        assert await run_scheduler_tick(env.ctx) is None

    async def test_missed_window_is_picked_up_later_same_day(self, env,
                                                            monkeypatch):
        """Бот лежал в 10:00 МСК и поднялся позже — дайджест всё равно уйдёт."""
        monkeypatch.setattr("app.runner._msk_now", lambda: self.AT_1230)
        env.ctx.cfg = replace(env.ctx.cfg, digest_hour_msk=12, send_delay=0)
        async with env.sessions() as s:
            await repo.kv_set(s, "digest_last_day", "2026-06-14")
            await s.commit()
        report = await run_scheduler_tick(env.ctx)
        assert report is not None

    async def test_tick_before_digest_hour_is_noop(self, env, monkeypatch):
        monkeypatch.setattr("app.runner._msk_now", lambda: self.AT_0830)
        env.ctx.cfg = replace(env.ctx.cfg, digest_hour_msk=9, send_delay=0)
        assert await run_scheduler_tick(env.ctx) is None

    async def test_background_digests_do_not_block_tick(self, env, monkeypatch):
        """v1.4: в фоновом режиме тик не ждёт рассылку — она идёт задачей,
        а тик возвращается сразу; повторный тик во время рассылки не
        запускает вторую (маркер дня + защита от наложения)."""
        import asyncio

        from app import runner

        env.ctx.cfg = replace(env.ctx.cfg, digest_hour_msk=0, send_delay=0)
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def slow_digests(ctx, weekly=True):
            calls.append(weekly)
            started.set()
            await release.wait()
            return {"daily": 1, "weekly": 0, "leftover": 0}

        monkeypatch.setattr(runner, "run_digests", slow_digests)
        try:
            # тик возвращается, не дожидаясь «долгой» рассылки
            res = await asyncio.wait_for(
                run_scheduler_tick(env.ctx, background_digests=True), timeout=1)
            assert res is None  # отчёт — асинхронный, тик уже свободен
            await asyncio.wait_for(started.wait(), timeout=1)
            assert runner._DIGEST_TASK is not None
            assert not runner._DIGEST_TASK.done()
            # второй тик, пока рассылка идёт: маркер дня стоит — дайджест
            # не перезапускается даже при прямом спавне
            await run_scheduler_tick(env.ctx, background_digests=True)
            runner._spawn_digests(env.ctx, weekly=True)  # защита от наложения
            assert len(calls) == 1
            release.set()
            report = await asyncio.wait_for(runner._DIGEST_TASK, timeout=1)
            assert report["daily"] == 1
        finally:
            if runner._DIGEST_TASK is not None:
                runner._DIGEST_TASK.cancel()
                try:
                    await runner._DIGEST_TASK
                except asyncio.CancelledError:
                    pass
                runner._DIGEST_TASK = None

    async def test_background_digest_failure_is_logged_not_raised(self, env,
                                                                  monkeypatch):
        """Фоновая задача ловит свои ошибки: тик и процесс живут дальше."""
        import asyncio

        from app import runner

        env.ctx.cfg = replace(env.ctx.cfg, digest_hour_msk=0, send_delay=0)

        async def broken_digests(ctx, weekly=True):
            raise RuntimeError("сеть легла")

        monkeypatch.setattr(runner, "run_digests", broken_digests)
        try:
            await run_scheduler_tick(env.ctx, background_digests=True)
            report = await asyncio.wait_for(runner._DIGEST_TASK, timeout=1)
            assert report == {}  # ошибка проглочена и залогирована
        finally:
            runner._DIGEST_TASK = None
