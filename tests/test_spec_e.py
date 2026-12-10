"""БЛОК E (новое ТЗ): воркер и каналы.

E1 — commit после каждого канала; E2 — здоровье каналов (fail_count,
last_ok_at, last_error, автоотключение на 96 неудачах, алерт админу,
сброс при включении); E3 — панель каналов с показателями; E4 —
/add_channel принимает любые формы ссылки на канал.
"""

from aiogram.methods import EditMessageText, SendMessage

from app import repo
from app.models import utcnow
from app.parsing import normalize_channel_ref
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

ADMIN = 8111750343

VACANCY_POST = {
    "id": 5,
    "created_at": utcnow().isoformat()[:19],
    "text": ("Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 лет, "
             "Django, PostgreSQL. Обязанности: разработка сервиса. "
             "Отклик: @hr_e_test"),
}


class FakeChannelClient:
    """Мок ChannelClient: по имени — посты, исключение или пусто."""

    def __init__(self, behavior: dict):
        self.behavior = behavior
        self.fetched: list[str] = []

    async def fetch_posts(self, name, **kwargs):
        self.fetched.append(name)
        act = self.behavior.get(name, [])
        if isinstance(act, Exception):
            raise act
        return list(act)


def make_worker(cfg, behavior):
    from worker.main import Worker

    w = Worker(cfg, channel_pause=0)
    w.channels = FakeChannelClient(behavior)
    return w


# ---------------------------------------------------------------- E1

class TestCommitPerChannel:
    async def test_fetch_failure_does_not_block_others(self, cfg, sessions):
        """Неудача чтения одного канала не мешает остальным: курсор и
        вакансии успешного канала зафиксированы (E1+E2)."""
        async with sessions() as s:
            await repo.add_channel(s, "good_jobs")
            await repo.add_channel(s, "bad_jobs")
            await s.commit()
        worker = make_worker(cfg, {
            "good_jobs": [VACANCY_POST],
            "bad_jobs": RuntimeError("channel exploded"),
        })
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            good = await repo.get_channel(s, "good_jobs")
            bad = await repo.get_channel(s, "bad_jobs")
            assert good.last_post_id == 5
            assert good.fail_count == 0
            assert bad.last_post_id == 0
            assert bad.fail_count == 1
            assert "channel exploded" in bad.last_error
            assert bad.enabled is True  # 1 < 96 — ещё не отключён

    async def test_crash_midway_keeps_earlier_channels(self, cfg, sessions,
                                                       monkeypatch):
        """Жёсткий сценарий: исключение ВНУТРИ обработки поста — данные
        ранее обработанных каналов уже закоммичены (E1).

        v1.7 T2: падение парсинга отдельного поста больше не валит
        channels_pass целиком (осознанная смена поведения): «ядовитый»
        пост изолирован savepoint'ом и пропускается, соседние каналы и
        посты обрабатываются, курсор двигается.

        v1.2: каналы не на первом чтении (курсоры выставлены заранее),
        иначе первый проход поставил бы только курсоры и parse не вызвался
        бы вовсе."""
        async with sessions() as s:
            await repo.add_channel(s, "first_jobs")
            await repo.add_channel(s, "second_jobs")
            await repo.set_channel_cursor(s, "first_jobs", 4)
            await repo.set_channel_cursor(s, "second_jobs", 6)
            await s.commit()
        worker = make_worker(cfg, {
            "first_jobs": [VACANCY_POST],
            "second_jobs": [dict(VACANCY_POST, id=7)],
        })

        import worker.main as wmain

        orig = wmain.parse_vacancy_text
        calls = []

        def fake_parse(text, **kwargs):
            calls.append(kwargs.get("source", ""))
            if "second_jobs" in kwargs.get("source", ""):
                raise RuntimeError("parse died")
            return orig(text, **kwargs)

        monkeypatch.setattr(wmain, "parse_vacancy_text", fake_parse)
        async with sessions() as s:
            # раньше: pytest.raises(RuntimeError) — исключение поста
            # роняло стадию; теперь изолировано (v1.7 T2)
            inserted, skipped = await worker.channels_pass(s)
            await s.commit()
        assert calls == ["channel:first_jobs", "channel:second_jobs"]
        async with sessions() as s:
            first = await repo.get_channel(s, "first_jobs")
            second = await repo.get_channel(s, "second_jobs")
            assert first.last_post_id == 5  # курсор зафиксирован
            assert second.last_post_id == 7  # курсор двигается и мимо «ядовитого» поста (T2)
            from sqlalchemy import select
            from app.models import Vacancy
            vacs = (await s.scalars(
                select(Vacancy).where(Vacancy.source == "channel:first_jobs"))).all()
            assert len(vacs) == 1


# ---------------------------------------------------------------- E2

class TestChannelHealth:
    async def test_fetch_failure_counts(self, cfg, sessions):
        async with sessions() as s:
            await repo.add_channel(s, "flaky")
            await s.commit()
        worker = make_worker(cfg, {"flaky": RuntimeError("timeout")})
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            ch = await repo.get_channel(s, "flaky")
            assert ch.fail_count == 1
            assert "timeout" in ch.last_error
            assert ch.last_ok_at is None

    async def test_empty_page_counts_as_failure(self, cfg, sessions):
        async with sessions() as s:
            await repo.add_channel(s, "gone_channel")
            await s.commit()
        worker = make_worker(cfg, {"gone_channel": []})
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            ch = await repo.get_channel(s, "gone_channel")
            assert ch.fail_count == 1
            assert "пустая" in ch.last_error

    async def test_success_resets_failures(self, cfg, sessions):
        async with sessions() as s:
            ch = await repo.add_channel(s, "revived")
            ch.fail_count = 10
            ch.last_error = "старая ошибка"
            await s.commit()
        worker = make_worker(cfg, {"revived": [VACANCY_POST]})
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            ch = await repo.get_channel(s, "revived")
            assert ch.fail_count == 0
            assert ch.last_error == ""
            assert ch.last_ok_at is not None

    async def test_96_failures_disable_channel(self, cfg, sessions):
        async with sessions() as s:
            ch = await repo.add_channel(s, "dying")
            ch.fail_count = 95
            await s.commit()
        worker = make_worker(cfg, {"dying": RuntimeError("again")})
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            ch = await repo.get_channel(s, "dying")
            assert ch.fail_count == 96
            assert ch.enabled is False  # отключён по здоровью

    async def test_alert_sent_once_for_health_disabled(self, env, sessions):
        """Тик планировщика алертит об отключённых по здоровью каналах —
        один раз (kv-ключ), в чат модерации."""
        from app import runner

        async with sessions() as s:
            ch = await repo.add_channel(s, "dead_jobs")
            ch.fail_count = 100
            ch.last_error = "вечно недоступен"
            ch.enabled = False
            await s.commit()
        await runner.run_scheduler_tick(env.ctx)
        await runner.run_scheduler_tick(env.ctx)
        alerts = [c.text for c in tgmock.calls_of(env.admin_bot, SendMessage)]
        assert any("dead_jobs" in t and "100" in t and "недоступен" in t
                   for t in alerts)
        # повторный тик — алерта больше нет (kv-ключ)
        n_before = len(tgmock.calls_of(env.admin_bot, SendMessage))
        await runner.run_scheduler_tick(env.ctx)
        assert len(tgmock.calls_of(env.admin_bot, SendMessage)) == n_before

    async def test_manually_disabled_not_alerted(self, env, sessions):
        from app import runner

        async with sessions() as s:
            ch = await repo.add_channel(s, "manual_off")
            ch.enabled = False
            ch.fail_count = 3  # отключён админом, не по здоровью
            await s.commit()
        await runner.run_scheduler_tick(env.ctx)
        alerts = [c.text for c in tgmock.calls_of(env.admin_bot, SendMessage)]
        assert not any("manual_off" in t for t in alerts)

    async def test_reenable_resets_health_and_alert_key(self, sessions, env):
        async with sessions() as s:
            ch = await repo.add_channel(s, "toggle_health")
            ch.fail_count = 96
            ch.enabled = False
            await s.commit()
            await repo.kv_set(s, "chan_alerted:toggle_health", "1")
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("adm:ch:toggle:toggle_health",
                                                  ADMIN)))
        async with sessions() as s:
            ch = await repo.get_channel(s, "toggle_health")
            assert ch.enabled is True
            assert ch.fail_count == 0
            assert ch.last_error == ""
            assert await repo.kv_get(s, "chan_alerted:toggle_health") is None


# ---------------------------------------------------------------- E3

class TestChannelsPanel:
    async def _seed(self, sessions):
        async with sessions() as s:
            await repo.add_channel(s, "healthy_jobs")
            flaky = await repo.add_channel(s, "flaky_jobs")
            flaky.fail_count = 5
            dead = await repo.add_channel(s, "dead_jobs")
            dead.fail_count = 96
            dead.enabled = False
            auto = await repo.add_channel(s, "auto_jobs")
            auto.auto_approve = True
            for i, status in enumerate(("pending", "approved", "rejected")):
                v = await repo.insert_parsed_vacancy(
                    s, make_pv(external_id=f"panel:{i}",
                               title=f"Panel Dev {i}",
                               source="channel:healthy_jobs"))
                if status != "pending":
                    await repo.decide_vacancy(s, v.id, status == "approved", 1)
            await s.commit()

    async def test_panel_shows_marks_stats_and_buttons(self, env, sessions):
        await self._seed(sessions)
        await feed(env, upd(1, callback_query=cbq("adm:channels", ADMIN)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        joined += "\n" + "\n".join(
            e.text for e in tgmock.calls_of(env.main_bot, EditMessageText)
            if e.text)
        assert "🟢 @healthy_jobs · +3 за 7д · ✅1 ❌1" in joined
        assert "🟡 @flaky_jobs" in joined
        assert "🔴 @dead_jobs" in joined
        assert "авто: да" in joined and "авто: нет" in joined
        datas = [d for kb in tgmock.sent_markups(env.main_bot)
                 for d in [b.callback_data for row in kb.inline_keyboard for b in row]]
        datas += [d for e in tgmock.calls_of(env.main_bot, EditMessageText)
                  if e.reply_markup
                  for d in [b.callback_data
                            for row in e.reply_markup.inline_keyboard for b in row]]
        assert "adm:ch:toggle:healthy_jobs" in datas
        assert "adm:ch:auto:healthy_jobs" in datas

    async def test_toggle_button(self, env, sessions):
        await self._seed(sessions)
        await feed(env, upd(1, callback_query=cbq("adm:ch:toggle:healthy_jobs",
                                                  ADMIN)))
        async with sessions() as s:
            assert (await repo.get_channel(s, "healthy_jobs")).enabled is False
        await feed(env, upd(2, callback_query=cbq("adm:ch:toggle:healthy_jobs",
                                                  ADMIN)))
        async with sessions() as s:
            assert (await repo.get_channel(s, "healthy_jobs")).enabled is True


# ---------------------------------------------------------------- E4

class TestAddChannelNormalization:
    def test_normalize_channel_ref(self):
        assert normalize_channel_ref("@my_jobs") == "my_jobs"
        assert normalize_channel_ref("my_jobs") == "my_jobs"
        assert normalize_channel_ref("t.me/my_jobs") == "my_jobs"
        assert normalize_channel_ref("t.me/s/my_jobs") == "my_jobs"
        assert normalize_channel_ref("https://t.me/my_jobs") == "my_jobs"
        assert normalize_channel_ref("https://t.me/s/my_jobs/") == "my_jobs"

    async def test_add_channel_accepts_all_forms(self, env, sessions,
                                                 monkeypatch):
        """E4: /add_channel понимает @name, t.me/s/name и полные ссылки."""

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                return [dict(VACANCY_POST)]

            async def close(self):
                return None

        monkeypatch.setattr(
            "app.tg_channels.ChannelClient", lambda: FakeClient())
        for raw in ("@new_jobs", "t.me/s/new_jobs", "https://t.me/new_jobs"):
            await feed(env, upd(len(tgmock.sent_texts(env.main_bot)) + 1,
                                message=msg(f"/add_channel {raw}", ADMIN)))
        async with sessions() as s:
            ch = await repo.get_channel(s, "new_jobs")
            assert ch is not None  # все три формы дали один канал
        assert any("уже в списке" in t
                   for t in tgmock.sent_texts(env.main_bot))
