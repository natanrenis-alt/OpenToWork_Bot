"""Тесты верификации, гейта и воркера (конвейер каналов, hirify-фильтры)."""
from types import SimpleNamespace

from app import repo
from app.gate import Gate
from app.verification import MathTask, check_answer, make_task
from app.models import utcnow


class TestVerification:
    def test_make_and_check(self):
        task = make_task()
        assert isinstance(task, MathTask)
        assert check_answer(task, str(task.answer))
        assert not check_answer(task, str(task.answer + 1))

    def test_tolerates_minus_sign_variants(self):
        t = MathTask("10 − 4", 6)
        assert check_answer(t, "6")

    def test_garbage_answer(self):
        t = make_task()
        assert not check_answer(t, "не знаю")


class TestGate:
    def _bot(self, status: str):
        async def get_chat_member(chat_id, user_id):
            return SimpleNamespace(status=status)
        return SimpleNamespace(get_chat_member=get_chat_member)

    async def test_member_ok(self):
        gate = Gate("chan", "chat", cache_sec=300)
        assert await gate.check(self._bot("member"), 1)

    async def test_left_blocked(self):
        gate = Gate("chan", "chat", cache_sec=300)
        assert not await gate.check(self._bot("left"), 1)
        assert not await gate.check(self._bot("kicked"), 1)

    async def test_cache(self):
        gate = Gate("chan", "chat", cache_sec=300)
        calls = []

        async def get_chat_member(chat_id, user_id):
            calls.append(chat_id)
            return SimpleNamespace(status="member")
        bot = SimpleNamespace(get_chat_member=get_chat_member)
        await gate.check(bot, 1)
        await gate.check(bot, 1)
        assert len(calls) == 2  # канал + чат, один проход — дальше кэш

    async def test_second_target_fails(self):
        statuses = iter(["member", "left"])

        async def get_chat_member(chat_id, user_id):
            return SimpleNamespace(status=next(statuses))
        gate = Gate("chan", "chat")
        assert not await gate.check(SimpleNamespace(get_chat_member=get_chat_member), 1)


class TestHirifyFilters:
    def test_free_source_only_telegram(self):
        from worker.hirify import Card, worth_taking

        tg = Card(vacancy_id=1, slug="a-b", title="Менеджер", source="telegram")
        scout = Card(vacancy_id=2, slug="c-d", title="Менеджер", source="scout")
        assert worth_taking(tg)
        assert not worth_taking(scout)

    def test_scam_rejected(self):
        from worker.hirify import Card, worth_taking

        assert not worth_taking(Card(vacancy_id=1, slug="a-b",
                                     title="Менеджер", source="telegram",
                                     is_scam=True))

    def test_english_rejected(self):
        from worker.hirify import Card, worth_taking

        assert not worth_taking(Card(
            vacancy_id=1, slug="a-b", title="Senior Engineer needed",
            tldr="Join our international team for exciting project",
            source="telegram"))

    def test_card_to_parsed(self):
        from worker.hirify import Card, TGContact, card_to_parsed

        card = Card(vacancy_id=7, slug="7-dev", title="Python Developer",
                    company="X", salary="от 2 000 USD", source="telegram")
        pv = card_to_parsed(card, "Полный текст вакансии на русском",
                            (TGContact("username", "hr_x", "@hr_x",
                                       "https://t.me/hr_x", "reveal"),))
        assert pv.external_id == "hirify:7"
        assert pv.primary_contact.value == "hr_x"
        assert pv.url == "https://hirify.me/jobs/7-dev"


class TestWorkerChannels:
    async def test_channels_pass(self, cfg, sessions):
        """Конвейер: посты канала → pending только свежие вакансии с контактом.

        v1.2: первый проход нового канала ставит только курсор (без залпа
        в модерацию), поэтому канал стартует с курсором 0 → сначала
        «первое чтение», затем настоящий проход по новым постам."""
        from worker.main import Worker

        fresh = utcnow().isoformat()[:19]
        posts = [
            {"id": 3, "created_at": fresh,
             "text": "Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 лет, "
                     "Django, PostgreSQL. Обязанности: разработка сервиса. "
                     "Отклик: @hr_test"},                     # вакансия — берём
            {"id": 2, "created_at": fresh, "text": "Всем привет, спасибо что вы с нами!"},
            {"id": 1, "created_at": "2020-01-01T00:00:00+00:00",
             "text": "Middle QA\nМосква, 2000$\nПисать: @qa_hr_старое"},  # старьё
        ]

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                return posts if name == "test_jobs" else []

        async with sessions() as s:
            await repo.add_channel(s, "test_jobs")
            await s.commit()

        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        # первое чтение: только курсор, модерацию не заваливаем (v1.2)
        async with sessions() as s:
            ch = [c for c in await repo.list_channels(s)
                  if c.name == "test_jobs"][0]
            assert ch.last_post_id == 3
            assert await repo.pending_unpushed(s) == []
        # следующий проход берёт посты новее курсора
        posts.append({"id": 5, "created_at": fresh,
                      "text": "Senior Python Developer\nУдалённо, 3000-5000$\n"
                              "Опыт от 3 лет, Django, PostgreSQL. Обязанности: "
                              "разработка сервиса. Писать: @hr_test"})
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            vacs = await repo.pending_unpushed(s)
            assert len(vacs) == 1
            assert vacs[0].external_id == "tg:test_jobs/5"
            assert vacs[0].contact_value == "hr_test"
            # курсор ушёл к последнему посту — старые не перечитаются
            ch = [c for c in await repo.list_channels(s)
                  if c.name == "test_jobs"][0]
            assert ch.last_post_id == 5

    async def test_cleanup_pass(self, cfg, sessions):
        from worker.main import Worker
        from app.textparse import parse_vacancy_text

        w = Worker(cfg)
        pv = parse_vacancy_text(
            "Senior Dev\nУдалённо, 1000$\nОпыт 2 года. Писать: @hr_old",
            source="channel:x", external_id="old:1",
            posted_at_iso="2026-01-01T00:00:00")
        async with sessions() as s:
            await repo.insert_parsed_vacancy(s, pv)
            await s.commit()
        async with sessions() as s:
            await w.cleanup_pass(s)
            await s.commit()
        async with sessions() as s:
            assert await repo.pending_unpushed(s) == []
