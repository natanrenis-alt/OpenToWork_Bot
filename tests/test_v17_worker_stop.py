"""v1.7 T6: корректная остановка воркера по SIGTERM/SIGINT.

Раньше main() звал asyncio.run(start()) без обработки сигналов: Railway
при деплое шлёт SIGTERM — процесс обрывался посреди прохода. Теперь
сигналы (и Ctrl+C) ставят событие остановки: пауза между проходами
просыпается мгновенно, текущая итерация канала/карточки доходит до конца
(всё обработанное закоммичено), затем цикл завершается и в finally
закрываются клиенты.
"""
import asyncio
from dataclasses import replace

from sqlalchemy import select

from app import repo
from app.models import Vacancy, utcnow
from tests.test_spec_e import VACANCY_POST, make_worker


class TestStartStop:
    async def test_request_stop_finishes_start_quickly(self, cfg):
        """start() с большим интервалом и замиканным run_once:
        request_stop() завершает задачу быстрее секунды, run_once
        вызван ровно один раз."""
        cfg = replace(cfg, worker_interval_min=600)
        from worker.main import Worker

        w = Worker(cfg, channel_pause=0)
        calls = []
        done = asyncio.Event()

        async def fake_run_once():
            calls.append(1)
            done.set()
            return {"channels": 0, "hirify": 0, "skipped": 0, "errors": 0}

        w.run_once = fake_run_once  # type: ignore[method-assign]
        task = asyncio.create_task(w.start())
        await asyncio.wait_for(done.wait(), timeout=5)
        assert len(calls) == 1
        w.request_stop()
        await asyncio.wait_for(task, timeout=1.0)  # < 1 c, не 600 мин
        assert len(calls) == 1  # второго прохода не было
        await w.stop()

    async def test_stop_before_run_once_skips_pass(self, cfg):
        """Событие уже стоит при старте — ни одного прохода не делаем."""
        cfg = replace(cfg, worker_interval_min=600)
        from worker.main import Worker

        w = Worker(cfg, channel_pause=0)
        calls = []

        async def fake_run_once():
            calls.append(1)
            return {}

        w.run_once = fake_run_once  # type: ignore[method-assign]
        w.request_stop()
        await asyncio.wait_for(w.start(), timeout=5)
        assert calls == []
        await w.stop()


class TestStopDuringChannelsPass:
    async def test_stop_interrupts_after_current_channel(self, cfg, sessions):
        """request_stop() во время channels_pass с 3 каналами: текущий
        канал обрабатывается до конца, остальные пропускаются."""
        names = ["aa_jobs", "bb_jobs", "cc_jobs"]
        async with sessions() as s:
            for name in names:
                await repo.add_channel(s, name)
                await repo.set_channel_cursor(s, name, 4)
            await s.commit()

        w_ref: list = []

        def posts_for(name: str) -> list[dict]:
            # у каждого канала свой заголовок и контакт — иначе дедуп по
            # fingerprint (title|company|description) съест вставки
            text = VACANCY_POST["text"].replace(
                "Senior Python Developer", f"Senior {name} Python Developer"
            ).replace("@hr_e_test", f"@hr_{name[:2]}")
            return [{"id": 5, "created_at": utcnow().isoformat()[:19],
                     "text": text}]

        TEST_CHANNELS = ("aa_jobs", "bb_jobs", "cc_jobs")

        class StoppingClient:
            """fetch_posts: первый же вызов ставит событие остановки —
            как SIGTERM, пришедший во время обработки первого канала.
            Сид-каналы init_db (20 штук) возвращают пустую страницу."""

            def __init__(self):
                self.fetched: list[str] = []

            async def fetch_posts(self, name, **kwargs):
                self.fetched.append(name)
                if name not in TEST_CHANNELS:
                    return []
                result = posts_for(name)
                w_ref[0].request_stop()
                return result

        from worker.main import Worker

        w = Worker(cfg, channel_pause=0)
        w_ref.append(w)
        w.channels = StoppingClient()
        async with sessions() as s:
            inserted, _ = await w.channels_pass(s)
            await s.commit()
        # первый канал прочитан и обработан ДОЛНОСТЬЮ (пост вставлен),
        # остальные два пропущены из-за остановки; сид-каналы (пустые
        # страницы) не считаются — до aa_jobs очередь дошла
        assert w.channels.fetched[-1] == "aa_jobs"
        assert not [n for n in w.channels.fetched if n in TEST_CHANNELS[1:]]
        assert inserted == 1
        async with sessions() as s:
            exts = set(await s.scalars(select(Vacancy.external_id)))
            assert "tg:aa_jobs/5" in exts
            assert "tg:bb_jobs/5" not in exts
            assert "tg:cc_jobs/5" not in exts

    async def test_no_stop_all_channels_processed(self, cfg, sessions):
        """Без остановки все три канала обрабатываются (контроль)."""
        async with sessions() as s:
            for name in ("aa_jobs", "bb_jobs", "cc_jobs"):
                await repo.add_channel(s, name)
                await repo.set_channel_cursor(s, name, 4)
            await s.commit()

        def posts_for(name: str) -> list[dict]:
            text = VACANCY_POST["text"].replace(
                "Senior Python Developer", f"Senior {name} Python Developer"
            ).replace("@hr_e_test", f"@hr_{name[:2]}")
            return [{"id": 5, "created_at": utcnow().isoformat()[:19],
                     "text": text}]

        TEST_CHANNELS = ("aa_jobs", "bb_jobs", "cc_jobs")

        class PlainClient:
            def __init__(self):
                self.fetched: list[str] = []

            async def fetch_posts(self, name, **kwargs):
                self.fetched.append(name)
                if name not in TEST_CHANNELS:
                    return []
                return posts_for(name)

        worker = make_worker(cfg, {})
        worker.channels = PlainClient()
        async with sessions() as s:
            inserted, _ = await worker.channels_pass(s)
            await s.commit()
        assert [n for n in worker.channels.fetched
                if n in TEST_CHANNELS] == list(TEST_CHANNELS)
        assert inserted == 3
