"""Интеграционные тесты слоя данных: вакансии, лайки, поиск, TTL, дайджесты."""
from datetime import timedelta

from app import repo
from app.models import utcnow
from app.parsing import ParsedVacancy
from app.textparse import parse_vacancy_text


def make_pv(title: str | None = None, contact="@hr_test",
            external_id="tg:test/1", source="channel:test",
            posted_days_ago: float = 0.0, roles_blob: str = "") -> ParsedVacancy:
    """Заготовка ParsedVacancy для тестов.

    A1: дедупликация теперь ловит одинаковое содержимое (title+company+
    контакт) независимо от external_id, поэтому по умолчанию заголовок
    подсаливается external_id — разным вакансиям в тестах нужны разные
    тексты. Явный title имеет приоритет (для тестов самого дедупа)."""
    if title is None:
        title = f"Senior Python Developer {external_id}"
    posted = (utcnow() - timedelta(days=posted_days_ago)).isoformat()[:19]
    blob = f"{title} {roles_blob}\nУдалённо, 3000-5000$.\nОпыт от 3 лет.\nОтклик: {contact}"
    return parse_vacancy_text(blob, source=source, external_id=external_id,
                              posted_at_iso=posted)


class TestVacancies:
    async def test_insert_and_dedup(self, session):
        v = await repo.insert_parsed_vacancy(session, make_pv())
        assert v is not None and v.status == "pending"
        assert "python" in v.roles
        dup = await repo.insert_parsed_vacancy(session, make_pv())
        assert dup is None

    async def test_moderation_lifecycle(self, session):
        v = await repo.insert_parsed_vacancy(session, make_pv())
        vacs = await repo.pending_unpushed(session)
        assert [x.id for x in vacs] == [v.id]
        await repo.mark_pushed(session, [v.id])
        assert await repo.pending_unpushed(session) == []
        decided = await repo.decide_vacancy(session, v.id, True, 8111750343)
        assert decided.status == "approved" and decided.approved_at
        # повторное решение игнорируется
        assert await repo.decide_vacancy(session, v.id, False, 8111750343) is None

    async def test_ttl_cleanup(self, session):
        old = await repo.insert_parsed_vacancy(session, make_pv(
            external_id="tg:test/old", posted_days_ago=30))
        fresh = await repo.insert_parsed_vacancy(session, make_pv(
            external_id="tg:test/fresh", posted_days_ago=1))
        await repo.decide_vacancy(session, old.id, True, 1)
        await repo.decide_vacancy(session, fresh.id, True, 1)
        # T6: FK на PostgreSQL строгие — пользователь должен существовать
        # (SQLite FK не проверял, поэтому раньше можно было без него)
        await repo.upsert_user(session, 42, "u42")
        await repo.add_sent(session, 42, old.id, "instant")
        removed = await repo.delete_expired_vacancies(session, ttl_days=21)
        assert removed == 1
        assert await repo.get_vacancy(session, old.id) is None
        assert await repo.get_vacancy(session, fresh.id) is not None


class TestLikes:
    async def test_toggle_vacancy_like(self, session):
        v = await repo.insert_parsed_vacancy(session, make_pv())
        await repo.upsert_user(session, 42, "u42")
        liked, count = await repo.toggle_vacancy_like(session, 42, v.id)
        assert (liked, count) == (True, 1)
        liked, count = await repo.toggle_vacancy_like(session, 42, v.id)
        assert (liked, count) == (False, 0)

    async def test_resume_like_and_favorites(self, session):
        await repo.upsert_user(session, 42, "cand")
        await repo.upsert_user(session, 100, "rec")
        await repo.set_candidate(session, 42, display_name="Анна",
                                 title="Account Manager", about="Опыт 4 года",
                                 roles=["account_manager"], levels=["senior"])
        liked, count = await repo.toggle_resume_like(session, 100, 42)
        assert (liked, count) == (True, 1)
        favs = await repo.my_favorites(session, 100)
        assert [c.user_id for c in favs] == [42]


class TestSearch:
    async def test_search_by_words(self, session):
        await repo.upsert_user(session, 1, "a")
        await repo.upsert_user(session, 2, "b")
        await repo.set_candidate(session, 1, display_name="A", title="Account Manager iGaming",
                                 about="опыт 4 года, ведение партнёров",
                                 roles=["account_manager"], levels=["senior"])
        await repo.set_candidate(session, 2, display_name="B", title="Python Developer",
                                 about="django, fastapi, опыт 5 лет",
                                 roles=["python"], levels=["middle"])
        found = await repo.search_candidates(session, ["account", "igaming"])
        assert [c.user_id for c in found] == [1]
        found = await repo.search_candidates(session, ["python"])
        assert [c.user_id for c in found] == [2]

    async def test_search_filters(self, session):
        await repo.upsert_user(session, 1, "a")
        await repo.set_candidate(session, 1, display_name="A", title="Python Dev",
                                 about="опыт", roles=["python"], levels=["senior"])
        assert await repo.search_candidates(session, ["python"], role="qa") == []
        assert await repo.search_candidates(session, ["python"], level="senior")
        assert await repo.search_candidates(session, ["python"], only_photo=True) == []

    async def test_inactive_hidden(self, session):
        await repo.upsert_user(session, 1, "a")
        await repo.set_candidate(session, 1, display_name="A", title="Python Dev",
                                 about="опыт", roles=["python"], levels=["middle"])
        await repo.toggle_candidate_active(session, 1)
        assert await repo.search_candidates(session, ["python"]) == []


class TestDistributionQueries:
    async def test_week_vacancies_matching(self, session):
        await repo.upsert_user(session, 42, "cand")
        cand = await repo.set_candidate(session, 42, display_name="C",
                                        title="Python Dev", about="x",
                                        roles=["python"], levels=["senior"],
                                        want_all=False)
        v_py = await repo.insert_parsed_vacancy(session, make_pv(
            external_id="tg:test/py", roles_blob="python django"))
        v_qa = await repo.insert_parsed_vacancy(session, make_pv(
            title="Senior QA Engineer", external_id="tg:test/qa",
            roles_blob="selenium автотесты"))
        await repo.decide_vacancy(session, v_py.id, True, 1)
        await repo.decide_vacancy(session, v_qa.id, True, 1)
        vacs, total = await repo.week_vacancies(session, cand, limit=10)
        assert total == 1 and vacs[0].id == v_py.id

    async def test_week_window(self, session):
        await repo.upsert_user(session, 42, "cand")
        cand = await repo.set_candidate(session, 42, display_name="C",
                                        title="Dev", about="x",
                                        roles=["python"], levels=["senior"],
                                        want_all=True)
        v = await repo.insert_parsed_vacancy(session, make_pv(
            external_id="tg:test/old", posted_days_ago=10))
        await repo.decide_vacancy(session, v.id, True, 1)
        # одобрена 10 дней назад — окно «за неделю» её уже не показывает
        v.approved_at = utcnow() - timedelta(days=10)
        await session.flush()
        vacs, total = await repo.week_vacancies(session, cand, limit=10)
        assert total == 0

    async def test_week_window_counts_by_approved_not_posted(self, session):
        """P0-5: спарсена 10 дней назад, одобрена только что — должна попасть."""
        await repo.upsert_user(session, 42, "cand")
        cand = await repo.set_candidate(session, 42, display_name="C",
                                        title="Dev", about="x",
                                        roles=["python"], levels=["senior"],
                                        want_all=True)
        v = await repo.insert_parsed_vacancy(session, make_pv(
            external_id="tg:test/late-approve", posted_days_ago=10))
        await repo.decide_vacancy(session, v.id, True, 1)  # approved_at = сейчас
        vacs, total = await repo.week_vacancies(session, cand, limit=10)
        assert total == 1 and vacs[0].id == v.id

    async def test_digest_due(self, session):
        await repo.upsert_user(session, 42, "c")
        await repo.set_candidate(session, 42, display_name="C", title="D",
                                 about="x", roles=["python"], levels=["senior"],
                                 frequency="daily")
        due = await repo.digest_due_candidates(session, "daily")
        assert [c.user_id for c in due] == [42]  # никогда не получал — должен
        await repo.mark_digest_done(session, [42])
        due = await repo.digest_due_candidates(session, "daily")
        assert due == []  # только что получил — не должен

    async def test_sent_dedup(self, session):
        v = await repo.insert_parsed_vacancy(session, make_pv())
        # T6: FK на PostgreSQL — пользователь должен существовать
        await repo.upsert_user(session, 42, "u42")
        assert await repo.sent_ids(session, 42, [v.id]) == set()
        await repo.add_sent(session, 42, v.id, "instant")
        assert await repo.sent_ids(session, 42, [v.id]) == {v.id}


class TestChannels:
    async def test_add_del(self, session):
        ch = await repo.add_channel(session, "@new_jobs", added_by=1)
        assert ch.name == "new_jobs"
        assert await repo.add_channel(session, "new_jobs") is None  # дубль
        assert await repo.del_channel(session, "new_jobs")
        assert not await repo.del_channel(session, "new_jobs")

    async def test_seed_created(self, session):
        channels = await repo.list_channels(session)
        assert len(channels) >= 20  # стартовый сид из конфига


class TestLooseDedup:
    """v1.4: нечёткий дедуп — репост с добавленной шапкой/хэштегами не
    проходит как новая вакансия (раньше ловил только точный fingerprint
    первых 400 символов, и шапка сдвигала весь текст)."""

    BODY = (
        "Компания FinTech Labs ищет разработчика в команду платёжных решений.\n"
        "Обязанности: разработка микросервисов на FastAPI, код-ревью, "
        "участие в проектировании архитектуры.\n"
        "Требования: Python 3.11, asyncio, PostgreSQL, Docker, "
        "опыт коммерческой разработки от трёх лет.\n"
        "Условия: белая зарплата, ДМС, обучение за счёт компании, "
        "гибкое расписание.\n"
        "Отклик: @hr_fintech"
    )

    def _orig_pv(self):
        return parse_vacancy_text(
            f"Senior Python Developer\n{self.BODY}",
            source="channel:jobs", external_id="tg:jobs/100",
            posted_at_iso=utcnow().isoformat()[:19])

    def _repost_pv(self):
        """Репост в другом канале: шапка сверху, хэштеги снизу."""
        return parse_vacancy_text(
            "🔥 ВАКАНСИЯ ДНЯ ОТ ПАРТНЁРОВ 🔥\n"
            f"Senior Python Developer\n{self.BODY}\n"
            "#удаленка #python #вакансии #remote",
            source="channel:jobs2", external_id="tg:jobs2/555",
            posted_at_iso=utcnow().isoformat()[:19])

    async def test_repost_with_shapka_is_dup(self, session):
        v = await repo.insert_parsed_vacancy(session, self._orig_pv())
        assert v is not None
        dup = await repo.insert_parsed_vacancy(session, self._repost_pv())
        assert dup is None  # тот же текст с шапкой — не новость

    async def test_other_vacancy_same_contact_inserts(self, session):
        """Другая вакансия того же рекрутера — не дубль (низкое пересечение)."""
        v = await repo.insert_parsed_vacancy(session, self._orig_pv())
        assert v is not None
        other = parse_vacancy_text(
            "Middle QA Engineer\n"
            "Компания FinTech Labs ищет тестировщика веб-сервисов.\n"
            "Обязанности: ручное и автотестирование, Selenium, pytest, "
            "написание тест-планов, регрессии.\n"
            "Требования: опыт от двух лет, понимание REST API, базовый SQL.\n"
            "Условия: оформление по ТК, удалённая работа.\n"
            "Отклик: @hr_fintech",
            source="channel:jobs", external_id="tg:jobs/101",
            posted_at_iso=utcnow().isoformat()[:19])
        v2 = await repo.insert_parsed_vacancy(session, other)
        assert v2 is not None

    async def test_short_texts_skip_loose_check(self, session):
        """Короткие тексты (< 20 токенов) сравниваются только точным
        fingerprint: нечёткое сравнение на мелких множествах прыгает."""
        v = await repo.insert_parsed_vacancy(session, make_pv(
            external_id="tg:short/1"))
        assert v is not None
        # тот же текст с шапкой, но карточка короткая — нечёткий дедуп
        # сознательно не срабатывает (защита от ложных срабатываний)
        short_repost = parse_vacancy_text(
            "🔥 ВАКАНСИЯ 🔥\nSenior Python Developer short\n"
            "Удалённо, 3000-5000$.\nОпыт от 3 лет.\nОтклик: @hr_test",
            source="channel:x", external_id="tg:x/9",
            posted_at_iso=utcnow().isoformat()[:19])
        v2 = await repo.insert_parsed_vacancy(session, short_repost)
        assert v2 is not None

    async def test_b5_author_rejected_allows_repost(self, session):
        """B5 сохраняется и в нечётком дедупе: свою rejected/closed вакансию
        рекрутер может отправить заново (пусть и с шапкой)."""
        from tests.test_v11_b import _mk_recruiter  # noqa: PLC0415 — локальный импорт

        async with session.begin_nested():
            await _mk_recruiter(session, 50)
        v = await repo.insert_parsed_vacancy(
            session, self._orig_pv(), author_user_id=50)
        await repo.decide_vacancy(session, v.id, False, 8111750343)
        await session.commit()
        again = await repo.insert_parsed_vacancy(
            session, self._repost_pv(), author_user_id=50)
        assert again is not None  # свой отказ — не дубль

    async def test_expired_old_vacancy_not_blocking(self, session):
        """Репост vacancy старше TTL — не дубль: старьё уже удалено из пула."""
        old = parse_vacancy_text(
            f"Senior Python Developer\n{self.BODY}",
            source="channel:jobs", external_id="tg:jobs/old",
            posted_at_iso=(utcnow() - timedelta(days=30)).isoformat()[:19])
        v = await repo.insert_parsed_vacancy(session, old)
        assert v is not None
        repost = await repo.insert_parsed_vacancy(session, self._repost_pv())
        assert repost is not None  # за окном TTL — сравнивать не с чем
