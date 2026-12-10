"""v1.7 T2: изоляция «ядовитых» постов/карточек в воркере.

Раньше исключение в обработке одного поста канала (парсинг, БД) валило
всю стадию channels_pass: курсор не двигался, ошибка повторялась каждый
проход, каналы по алфавиту после сбойного не обрабатывались. В hirify_pass
ловились только HirifyError-наследники — ValueError из resp.json() или
ошибка БД роняли проход и повторялись на той же карточке.

Теперь: пост изолирован savepoint'ом (курсор всё равно двигается), сбой
обработки канала после успешного fetch роняет только канал (без
channel_fail — это не нездоровье), неожидаемое исключение карточки hirify
копит счётчик неудач и после 3 проходов подряд ставит надгробие. Счётчик
errors идёт в пульс (worker_last_stats) и строку админ-статистики.
"""
import json

from sqlalchemy import select

from app import repo
from app.handlers.admin import render_stats
from app.models import SeenExternalId, Vacancy, utcnow
from tests.test_spec_e import VACANCY_POST, make_worker


def _post(pid: int, text: str | None = None) -> dict:
    return {"id": pid, "created_at": utcnow().isoformat()[:19],
            "text": text if text is not None else VACANCY_POST["text"]}


class TestPoisonPostIsolated:
    async def test_poison_post_does_not_block_neighbours(self, cfg, sessions,
                                                         monkeypatch):
        """Пост, на котором parse_vacancy_text кидает исключение, не мешает
        вставке соседнего поста и второго канала; курсор двигается."""
        import worker.main as wmain

        async with sessions() as s:
            await repo.add_channel(s, "a_jobs")
            await repo.add_channel(s, "b_jobs")
            await repo.set_channel_cursor(s, "a_jobs", 4)
            await repo.set_channel_cursor(s, "b_jobs", 4)
            await s.commit()
        # a_jobs: пост 5 — «ядовитый», пост 6 — обычный; тексты разные,
        # иначе дедуп по fingerprint съест вторую вставку
        worker = make_worker(cfg, {
            "a_jobs": [_post(5), _post(6, VACANCY_POST["text"] + " (филиал А)")],
            "b_jobs": [_post(5, VACANCY_POST["text"].replace("@hr_e_test",
                                                              "@hr_b_test"))],
        })
        orig = wmain.parse_vacancy_text

        def fake_parse(text, **kwargs):
            if kwargs.get("external_id") == "tg:a_jobs/5":
                raise ValueError("ядовый JSON")
            return orig(text, **kwargs)

        monkeypatch.setattr(wmain, "parse_vacancy_text", fake_parse)
        async with sessions() as s:
            inserted, skipped = await worker.channels_pass(s)
            await s.commit()
        assert inserted == 2  # пост 6 канала a_jobs и пост 5 канала b_jobs
        assert skipped == 1   # «ядовитый» пост
        async with sessions() as s:
            a = await repo.get_channel(s, "a_jobs")
            b = await repo.get_channel(s, "b_jobs")
            assert a.last_post_id == 6  # курсор двигается и мимо яда
            assert b.last_post_id == 5
            exts = set(await s.scalars(select(Vacancy.external_id)))
            assert "tg:a_jobs/5" not in exts  # яд не вставлен
            assert "tg:a_jobs/6" in exts
            assert "tg:b_jobs/5" in exts

    async def test_poison_post_counts_in_pass_errors(self, cfg, sessions,
                                                     monkeypatch):
        """Исключение поста инкрементирует счётчик ошибок прохода."""
        import worker.main as wmain

        async with sessions() as s:
            await repo.add_channel(s, "a_jobs")
            await repo.set_channel_cursor(s, "a_jobs", 4)
            await s.commit()
        worker = make_worker(cfg, {"a_jobs": [_post(5)]})
        orig = wmain.parse_vacancy_text
        monkeypatch.setattr(
            wmain, "parse_vacancy_text",
            lambda text, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
            if kw.get("external_id") == "tg:a_jobs/5" else orig(text, **kw))
        async with sessions() as s:
            await worker.channels_pass(s)
            await s.commit()
        assert worker._pass_errors == 1

    async def test_channel_body_failure_alerts_and_skips_channel(
            self, cfg, sessions, monkeypatch):
        """Сбой обработки канала ПОСЛЕ успешного fetch: канал пропускается,
        channel_fail НЕ вызывается (это не нездоровье), алерт админу,
        следующий канал обрабатывается."""
        import worker.main as wmain

        async with sessions() as s:
            await repo.add_channel(s, "a_jobs")
            await repo.add_channel(s, "z_jobs")
            await repo.set_channel_cursor(s, "a_jobs", 4)
            await repo.set_channel_cursor(s, "z_jobs", 4)
            await s.commit()
        worker = make_worker(cfg, {
            "a_jobs": [_post(5)],
            "z_jobs": [_post(5)],
        })
        alerts: list[str] = []

        async def fake_alert(category, detail="", tail=""):
            alerts.append(category)

        worker._alert = fake_alert  # type: ignore[method-assign]

        # a_jobs падает ВНУТРИ обработки (после fetch): channel_ok ломаем
        orig_ok = wmain.repo.channel_ok

        async def fake_channel_ok(s, name):
            if name == "a_jobs":
                raise RuntimeError("db exploded mid-channel")
            return await orig_ok(s, name)

        monkeypatch.setattr(wmain.repo, "channel_ok", fake_channel_ok)
        async with sessions() as s:
            inserted, _skipped = await worker.channels_pass(s)
            await s.commit()
        assert inserted == 1  # z_jobs обработан
        assert alerts == ["воркер · канал a_jobs"]
        async with sessions() as s:
            a = await repo.get_channel(s, "a_jobs")
            assert a.fail_count == 0  # channel_fail не вызывался
            assert a.last_post_id == 4  # курсор не двигался — пост повторится
            z = await repo.get_channel(s, "z_jobs")
            assert z.last_post_id == 5


class TestHirifyCardIsolated:
    def _mk_worker(self, cfg, fake):
        from worker.main import Worker

        async def _client():
            return fake

        w = Worker(cfg, channel_pause=0)
        w._ensure_hirify_logged_in = _client  # type: ignore[method-assign]
        return w

    async def test_unexpected_exception_skips_card_but_pass_survives(
            self, cfg, sessions, monkeypatch):
        """fetch_detail кидает ValueError на первой карточке — вторая
        обрабатывается; после 3 проходов подряд у первой появляется
        надгробие."""
        from worker.hirify import Card, ContactsResult, TGContact

        async def _no_sleep(sec):
            return None

        monkeypatch.setattr("worker.main.asyncio.sleep", _no_sleep)

        bad = Card(vacancy_id=77, slug="bad-card", source="telegram",
                   title="Менеджер поддержки", tldr="Опыт от года",
                   created_at=utcnow().isoformat())
        good = Card(vacancy_id=78, slug="good-card", source="telegram",
                    title="Аналитик данных", tldr="Опыт от двух лет",
                    created_at=utcnow().isoformat())

        class Fake:
            def __init__(self):
                self.detail_calls: list[str] = []
                self.contacts_calls: list[str] = []

            async def fetch_catalog(self, params):
                return [bad, good]

            async def fetch_detail(self, slug):
                self.detail_calls.append(slug)
                if slug == "bad-card":
                    raise ValueError("resp is not json")
                return {"clear_text": "Полный текст вакансии на русском " * 5}

            async def fetch_contacts(self, slug):
                self.contacts_calls.append(slug)
                return ContactsResult(contacts=(
                    TGContact("username", "hr_78", "@hr_78",
                              "https://t.me/hr_78", "reveal"),))

        fake = Fake()
        w = self._mk_worker(cfg, fake)
        for _ in range(3):  # три прохода подряд
            async with sessions() as s:
                inserted, _ = await w.hirify_pass(s)
                await s.commit()
        # вторая карточка вставлена с первого прохода, дальше — дедуп
        async with sessions() as s:
            v = await s.scalar(select(Vacancy).where(
                Vacancy.external_id == "hirify:78"))
            assert v is not None
            # после 3 неудач подряд у «ядовитой» — надгробие
            grave = await s.get(SeenExternalId, "hirify:77")
            assert grave is not None
        assert fake.detail_calls.count("bad-card") == 3
        assert fake.detail_calls.count("good-card") == 1
        assert fake.contacts_calls == ["good-card"]  # контакты дёргались
        # счётчик неудач дожил до надгробия
        assert w._card_fails[77] == 3

    async def test_success_resets_card_fail_counter(self, cfg, sessions,
                                                    monkeypatch):
        """Успех после неудач сбрасывает счётчик карточки: следующая серия
        неудач снова копится с нуля (не ставит надгробие раньше времени)."""
        from worker.hirify import Card, ContactsResult, TGContact

        async def _no_sleep(sec):
            return None

        monkeypatch.setattr("worker.main.asyncio.sleep", _no_sleep)

        card = Card(vacancy_id=55, slug="flaky", source="telegram",
                    title="Менеджер поддержки", tldr="Опыт от года",
                    created_at=utcnow().isoformat())
        state = {"fail_next": True}

        class Fake:
            async def fetch_catalog(self, params):
                return [card]

            async def fetch_detail(self, slug):
                if state["fail_next"]:
                    state["fail_next"] = False
                    raise ValueError("glitch")
                state["fail_next"] = True
                return {"clear_text": "Полный текст вакансии на русском " * 5}

            async def fetch_contacts(self, slug):
                return ContactsResult(contacts=(
                    TGContact("username", "hr_55", "@hr_55",
                              "https://t.me/hr_55", "reveal"),))

        w = self._mk_worker(cfg, Fake())
        for _ in range(3):  # чередование: сбой → успех → сбой
            async with sessions() as s:
                await w.hirify_pass(s)
                await s.commit()
        async with sessions() as s:
            # надгробия нет: серия никогда не достигала 3 подряд
            assert await s.get(SeenExternalId, "hirify:55") is None


class TestErrorsInStats:
    async def test_errors_key_in_worker_last_stats(self, cfg, sessions,
                                                   monkeypatch):
        """stats["errors"] > 0 попадает в пульс worker_last_stats (KV)."""
        import worker.main as wmain

        async with sessions() as s:
            await repo.add_channel(s, "a_jobs")
            await repo.set_channel_cursor(s, "a_jobs", 4)
            await s.commit()
        worker = make_worker(cfg, {"a_jobs": [_post(5)]})
        orig = wmain.parse_vacancy_text
        monkeypatch.setattr(
            wmain, "parse_vacancy_text",
            lambda text, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
            if kw.get("external_id") == "tg:a_jobs/5" else orig(text, **kw))
        stats = await worker.run_once()
        assert stats["errors"] > 0
        async with sessions() as s:
            raw = await repo.kv_get(s, "worker_last_stats")
            assert raw is not None
            assert json.loads(raw)["errors"] == stats["errors"]

    async def test_clean_pass_has_zero_errors(self, cfg, sessions):
        """Без «ядовитых» постов errors = 0 (ключ есть и равен нулю)."""
        async with sessions() as s:
            await repo.add_channel(s, "a_jobs")
            await repo.set_channel_cursor(s, "a_jobs", 4)
            await s.commit()
        worker = make_worker(cfg, {"a_jobs": [_post(5)]})
        stats = await worker.run_once()
        assert stats["errors"] == 0

    async def test_admin_stats_shows_errors_fragment(self, session):
        """Админ-статистика: errors > 0 в пульсе → в строке «Воркер: …»
        появляется «, ошибок: N»; старые пульсы без ключа — без фрагмента."""
        from datetime import datetime, timezone

        await repo.kv_set(session, "worker_heartbeat",
                          datetime.now(timezone.utc).isoformat())
        await repo.kv_set(session, "worker_last_stats",
                          json.dumps({"channels": 1, "hirify": 0,
                                      "skipped": 2, "errors": 3}))
        stats = await repo.admin_stats(session)
        assert stats["worker_errors"] == 3
        text = render_stats(stats)
        assert ", ошибок: 3" in text
        # старый пульс без ключа errors — фрагмента нет
        await repo.kv_set(session, "worker_last_stats",
                          json.dumps({"channels": 1, "hirify": 0,
                                      "skipped": 2}))
        stats2 = await repo.admin_stats(session)
        assert stats2["worker_errors"] == 0
        assert "ошибок" not in render_stats(stats2)
