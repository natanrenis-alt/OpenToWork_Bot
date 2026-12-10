"""v1.7 T8: явный поиск вакансий по словам для кандидата (/find).

Профиль кандидата в поиске НЕ учитывается — это явный запрос: слова
ищутся в названии, компании и описании одобренных вакансий в окне TTL,
% и _ экранируются (не wildcard), страницы стабильны через anchor (T5),
запрос живёт в FSM (можно вводить новый сразу), рекрутеру без профиля
кандидата — подсказка пройти анкету.
"""
from datetime import timedelta

from app import repo, texts
from app.models import utcnow
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

UID = 42
PAGE = 5  # BROWSE_PAGE_SIZE по умолчанию
CAND = dict(display_name="C", title="Python Dev", about="x",
            roles=["python"], levels=["senior"])


async def _mk_candidate(s, uid: int = UID) -> None:
    await repo.upsert_user(s, uid, f"u{uid}")
    await repo.set_candidate(s, uid, frequency="instant", **CAND)


async def _vac(s, ext: str, *, title="Senior Python Developer",
               company="", description="", approved=True, status=None,
               posted_days_ago=0.0, backdate=True) -> int:
    v = await repo.insert_parsed_vacancy(
        s, make_pv(external_id=ext, posted_days_ago=posted_days_ago))
    if title:
        v.title = title
    if company:
        v.company = company
    if description:
        v.description = description
    if approved:
        await repo.decide_vacancy(s, v.id, True, 1)
        if backdate:
            v.approved_at = utcnow() - timedelta(seconds=2)
    if status:
        v.status = status
    await s.flush()
    return v.id


class TestSearchVacanciesRepo:
    async def test_word_found_in_title_company_description(self, session):
        async with session:
            await _mk_candidate(session)
            await _vac(session, "tg:f/t1", title="Golang Developer")
            await _vac(session, "tg:f/c1", company="GolangCorp")
            await _vac(session, "tg:f/d1", description="нужен golang в команду")
            await _vac(session, "tg:f/no", title="Дизайнер", company="X",
                       description="интерфейсы")
            await session.commit()
        vacs, total = await repo.search_vacancies(
            session, ["golang"], ttl_days=21, limit=10, offset=0, until=None)
        assert total == 3
        assert len(vacs) == 3

    async def test_latin_case_insensitive(self, session):
        async with session:
            await _vac(session, "tg:f/up", title="Senior PYTHON Developer")
            await session.commit()
        for q in ("python", "PYTHON", "Python", "PyThOn"):
            vacs, total = await repo.search_vacancies(
                session, [q], ttl_days=21, limit=10, offset=0, until=None)
            assert total == 1, q

    async def test_wildcards_are_literals(self, session):
        """% и _ в запросе — литералы, не wildcard."""
        async with session:
            await _vac(session, "tg:f/pct",
                       description="Заработок 100% от продаж")
            await _vac(session, "tg:f/other", title="Support Specialist",
                       company="Other", description="без процентов")
            await session.commit()
        # «100%» не матчит всё подряд — только вакансию с буквально «100%»
        vacs, total = await repo.search_vacancies(
            session, ["100%"], ttl_days=21, limit=10, offset=0, until=None)
        assert total == 1 and vacs[0].external_id == "tg:f/pct"
        # «_» не матчит любой символ: a_b не находит «axb»
        async with session:
            await _vac(session, "tg:f/axb", title="axb thing")
            await session.commit()
        vacs, total = await repo.search_vacancies(
            session, ["a_b"], ttl_days=21, limit=10, offset=0, until=None)
        assert total == 0

    async def test_only_approved_and_fresh(self, session):
        async with session:
            await _vac(session, "tg:f/ok", title="Fresh Approved Job")
            await _vac(session, "tg:f/pending", title="Pending Job",
                       approved=False)
            await _vac(session, "tg:f/rejected", title="Rejected Job",
                       approved=False, status="rejected")
            await _vac(session, "tg:f/hidden", title="Hidden Job",
                       approved=False, status="hidden")
            await _vac(session, "tg:f/old", title="Old Job",
                       posted_days_ago=30)
            await session.commit()
        vacs, total = await repo.search_vacancies(
            session, ["job"], ttl_days=21, limit=10, offset=0, until=None)
        exts = {v.external_id for v in vacs}
        assert exts == {"tg:f/ok"}
        assert total == 1

    async def test_until_caps_the_slice(self, session):
        """approved_at <= until: срез исключает одобренные «в будущем»
        относительно anchor (стабильность страниц)."""
        async with session:
            await _vac(session, "tg:f/old-slice", title="Slice Old Job")
            await session.commit()
        vacs, total = await repo.search_vacancies(
            session, ["job"], ttl_days=21, limit=10, offset=0,
            until=utcnow() - timedelta(days=1))
        assert total == 0

    async def test_total_capped_at_hundred(self, session):
        """Потолок total = 100; offset+limit за потолок не выходят."""
        async with session:
            for i in range(105):
                await _vac(session, f"tg:f/many{i}",
                           title=f"Many Job {i}", backdate=False)
            await session.commit()
        vacs, total = await repo.search_vacancies(
            session, ["many"], ttl_days=21, limit=10, offset=0, until=None)
        assert total == 100
        vacs, total = await repo.search_vacancies(
            session, ["many"], ttl_days=21, limit=10, offset=100, until=None)
        assert total == 100
        assert vacs == []  # за потолком страницы нет
        vacs, total = await repo.search_vacancies(
            session, ["many"], ttl_days=21, limit=10, offset=98, until=None)
        assert len(vacs) == 2  # ровно до потолка


class TestFindHandlers:
    async def test_full_flow(self, env, sessions):
        async with sessions() as s:
            await _mk_candidate(s)
            await _vac(s, "tg:f/h1", title="Senior Golang Developer")
            await _vac(s, "tg:f/h2", title="Middle Golang Developer")
            await s.commit()
        await feed(env, upd(1, message=msg("/find", UID)))
        assert any(texts.FIND_PROMPT in t
                   for t in tgmock.sent_texts(env.main_bot))
        await feed(env, upd(2, message=msg("golang", UID)))
        cards = [t for t in tgmock.sent_texts(env.main_bot)
                 if "Golang Developer" in t]
        assert len(cards) == 2
        # карточки помечены как просмотренные (browse) — повторный поиск
        # не дублирует add_sent, но карточки приходят снова
        async with sessions() as s:
            vacs, _total = await repo.search_vacancies(
                s, ["golang"], ttl_days=21, limit=10, offset=0, until=None)
            assert len(await repo.sent_ids(
                s, UID, [v.id for v in vacs])) == 2

    async def test_too_short_query(self, env, sessions):
        async with sessions() as s:
            await _mk_candidate(s)
            await s.commit()
        await feed(env, upd(1, message=msg("/find", UID)))
        await feed(env, upd(2, message=msg("a ?", UID)))
        assert any(texts.FIND_TOO_SHORT in t
                   for t in tgmock.sent_texts(env.main_bot))
        # состояние живо — можно сразу ввести нормальный запрос
        assert "Find" in (await get_state(env, UID) or "")

    async def test_empty_result(self, env, sessions):
        async with sessions() as s:
            await _mk_candidate(s)
            await s.commit()
        await feed(env, upd(1, message=msg("/find", UID)))
        await feed(env, upd(2, message=msg("cobol", UID)))
        assert any(texts.FIND_EMPTY in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_state_survives_after_first_page(self, env, sessions):
        """Состояние Find.query не сбрасывается после первой страницы —
        новый запрос обрабатывается без повторного /find."""
        async with sessions() as s:
            await _mk_candidate(s)
            await _vac(s, "tg:f/s1", title="Rust Engineer")
            await s.commit()
        await feed(env, upd(1, message=msg("/find", UID)))
        await feed(env, upd(2, message=msg("rust", UID)))
        n = len(tgmock.sent_texts(env.main_bot))
        await feed(env, upd(3, message=msg("golang nothing", UID)))
        assert any(texts.FIND_EMPTY in t
                   for t in tgmock.sent_texts(env.main_bot)[n:])

    async def test_pagination_stable_anchor(self, env, sessions):
        """7 результатов: «Ещё ›» с anchor; новая одобренная вакансия не
        меняет вторую страницу и total."""
        async with sessions() as s:
            await _mk_candidate(s)
            for i in range(7):
                await _vac(s, f"tg:f/p{i}", title=f"Kotlin Dev {i}")
            await s.commit()
        await feed(env, upd(1, message=msg("/find", UID)))
        await feed(env, upd(2, message=msg("kotlin", UID)))
        shown = [t for t in tgmock.sent_texts(env.main_bot)
                 if "Kotlin Dev" in t]
        assert len(shown) == PAGE
        assert any("Найдено вакансий: 7" in t
                   for t in tgmock.sent_texts(env.main_bot))
        # кнопка «Ещё ›» с anchor
        more = None
        for markup in reversed(tgmock.sent_markups(env.main_bot)):
            for row in markup.inline_keyboard:
                for btn in row:
                    if btn.text == "Ещё ›":
                        more = btn.callback_data
        assert more and more.startswith("fnd:5:") and len(more.encode()) <= 64
        # между страницами одобрили новую Kotlin-вакансию
        async with sessions() as s:
            await _vac(s, "tg:f/pnew", title="Kotlin Dev NEW", backdate=False)
            await s.commit()
        await feed(env, upd(3, callback_query=cbq(more, UID)))
        page2 = [t for t in tgmock.sent_texts(env.main_bot)
                 if "Kotlin Dev" in t][PAGE:]
        assert len(page2) == 2                     # остаток среза (7 - 5)
        assert not any("NEW" in t for t in page2)  # новая не попала в срез
        assert any("Найдено вакансий: 7" in t      # total стабилен
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_expired_fsm_shows_alert(self, env, sessions):
        """find_q в FSM нет (сброшен) — алерт FIND_EXPIRED."""
        async with sessions() as s:
            await _mk_candidate(s)
            await _vac(s, "tg:f/x1", title="Elixir Dev")
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("fnd:0:1700000000", UID)))
        from aiogram.methods import AnswerCallbackQuery

        answers = tgmock.calls_of(env.main_bot, AnswerCallbackQuery)
        assert any(a.text == texts.FIND_EXPIRED and a.show_alert
                   for a in answers)

    async def test_recruiter_without_candidate_profile_gets_hint(self, env,
                                                                 sessions):
        """Рекрутер без профиля кандидата: подсказка пройти анкету."""
        async with sessions() as s:
            await repo.upsert_user(s, UID, "u42")
            await repo.set_recruiter(s, UID, display_name="Rec")
            await s.commit()
        await feed(env, upd(1, message=msg("/find", UID)))
        assert any(texts.ROLE_CHOICE in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_menu_resets_find_state(self, env, sessions):
        """/menu выводит из состояния Find.query (глобальный хендлер)."""
        async with sessions() as s:
            await _mk_candidate(s)
            await s.commit()
        await feed(env, upd(1, message=msg("/find", UID)))
        assert "Find" in (await get_state(env, UID) or "")
        await feed(env, upd(2, message=msg("/menu", UID)))
        assert await get_state(env, UID) is None
