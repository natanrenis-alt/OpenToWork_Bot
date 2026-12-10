"""F6: дайджест и «Вакансии за неделю» не грузят все вакансии целиком.

Раньше week_vacancies/digest_vacancies на КАЖДОГО пользователя делали
select(Vacancy) — ORM-строки всего окна (description до пары КБ, skills,
контакты), чтобы отфильтровать роль/грейд в Python. Теперь шаг 1 — лёгкий
SELECT колонок матчинга (id/roles/grade/work_format/salary/approved_at),
шаг 2 — полные строки одним IN-запросом только для отправляемой страницы.

Поведение (состав и порядок результата) не изменилось — проверяем
эквивалентность на страницах и фильтрах, плюс SQL-страж: запрос без IN
не выбирает description, а description выбирается только в IN-запросе
страницы.
"""
from datetime import timedelta

from sqlalchemy import event, select

from app import repo
from app.models import Vacancy, utcnow
from tests.test_repo import make_pv

CAND = dict(display_name="C", title="Python Dev", about="x",
            roles=["python"], levels=["senior"], frequency="daily")


async def _mk_cand(s, uid: int = 42):
    # PostgreSQL строго держит FK: строка в users обязательна
    # (SQLite прощает, поэтому дефект всплыл только в прогоне на PG)
    await repo.upsert_user(s, uid)
    return await repo.set_candidate(s, uid, **CAND)


async def _mk_vac(s, ext: str, *, title: str | None = None,
                  roles: list[str] | None = None,
                  approved: bool = True) -> Vacancy:
    v = await repo.insert_parsed_vacancy(
        s, make_pv(external_id=ext, title=title, posted_days_ago=1))
    if roles is not None:
        v.roles = roles  # детерминированный неродной матчинг
    if approved:
        await repo.decide_vacancy(s, v.id, True, 1)
    await s.commit()
    return v


class TestWeekVacanciesBehavior:
    async def test_pages_and_total(self, session):
        for i in range(4):
            await _mk_vac(session, f"tg:f6/w{i}")
        await _mk_vac(session, "tg:f6/wx", roles=["designer"])  # не подходит
        cand = await _mk_cand(session)
        page0, total = await repo.week_vacancies(session, cand, limit=2)
        page1, total2 = await repo.week_vacancies(session, cand, limit=2,
                                                  offset=2)
        assert total == total2 == 4
        assert len(page0) == 2 and len(page1) == 2
        ids0 = {v.id for v in page0}
        ids1 = {v.id for v in page1}
        assert ids0.isdisjoint(ids1)  # страницы не пересекаются
        # полные ORM-строки: description доступен (карточка строится)
        assert all(v.description or v.title for v in page0)
        # порядок — от свежих к старым (approved_at desc)
        times = [v.approved_at for v in page0 + page1]
        assert times == sorted(times, reverse=True)

    async def test_exclude_ids(self, session):
        await _mk_vac(session, "tg:f6/e1")
        await _mk_vac(session, "tg:f6/e2")
        cand = await _mk_cand(session)
        vacs, total = await repo.week_vacancies(
            session, cand, limit=10, exclude_ids={v.id for v in
                                                  (await session.scalars(
                                                      select(Vacancy))).all()[:1]})
        assert total == 1 and len(vacs) == 1

    async def test_pending_not_in_feed(self, session):
        await _mk_vac(session, "tg:f6/p1", approved=False)
        await _mk_vac(session, "tg:f6/p2")
        cand = await _mk_cand(session)
        _, total = await repo.week_vacancies(session, cand, limit=10)
        assert total == 1


class TestDigestVacanciesBehavior:
    async def test_since_and_sent_filter(self, session):
        cand = await _mk_cand(session)
        old = await _mk_vac(session, "tg:f6/d0", approved=True)
        old.approved_at = utcnow() - timedelta(days=10)  # вне окна
        await session.commit()
        v1 = await _mk_vac(session, "tg:f6/d1")
        v2 = await _mk_vac(session, "tg:f6/d2")
        await repo.add_sent(session, 42, v1.id, "daily")
        await session.commit()
        since = utcnow() - timedelta(days=7)
        vacs, total = await repo.digest_vacancies(session, cand, since, 10)
        assert total == 1
        assert [v.id for v in vacs] == [v2.id]

    async def test_pagination(self, session):
        cand = await _mk_cand(session)
        for i in range(3):
            await _mk_vac(session, f"tg:f6/dp{i}")
        since = utcnow() - timedelta(days=7)
        p0, total = await repo.digest_vacancies(session, cand, since, 2)
        p1, total2 = await repo.digest_vacancies(session, cand, since, 2,
                                                 offset=2)
        assert total == total2 == 3
        assert len(p0) == 2 and len(p1) == 1


class TestLightQuery:
    async def test_full_rows_loaded_only_for_page(self, session, engine):
        """SQL-страж: матчинг идёт без description, полный SELECT c
        description — только IN-запрос страницы."""
        cand = await _mk_cand(session)
        for i in range(4):
            await _mk_vac(session, f"tg:f6/l{i}")
        await session.commit()
        session.rollback()  # чистая сессия для запросов ниже

        stmts: list[str] = []

        def _capture(_conn, _cursor, statement, _params, _ctx, _many):
            stmts.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", _capture)
        try:
            vacs, total = await repo.week_vacancies(session, cand, limit=2)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _capture)

        assert total == 4 and len(vacs) == 2
        selects = [s for s in stmts
                   if "FROM vacancies" in s and s.lstrip().upper().startswith("SELECT")]
        light = [s for s in selects if " IN " not in s]
        heavy = [s for s in selects if " IN " in s]
        assert light, "лёгкий SELECT матчинга не найден"
        # лёгкий шаг не тянет description/skills
        for s in light:
            assert "description" not in s, s
            assert "skills" not in s, s
        # description выбирается ровно один раз — в IN-запросе страницы
        assert len(heavy) == 1
        assert "description" in heavy[0]
