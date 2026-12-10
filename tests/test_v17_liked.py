"""v1.7 T9: «Понравившиеся вакансии» (/liked).

Лайкнутые ❤️ вакансии пользователя: порядок по времени лайка (свежий
сверху), скрытые/закрытые не показываются, пагинация lkd:<offset>,
чужие лайки не видны, карточки уходят без записи в sent_vacancies.
"""
from datetime import timedelta

from sqlalchemy import select

from app import repo, texts
from app.models import SentVacancy, utcnow
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

UID = 42
OTHER = 43
PAGE = 5  # BROWSE_PAGE_SIZE по умолчанию


async def _mk_candidate(s, uid: int) -> None:
    await repo.upsert_user(s, uid, f"u{uid}")
    await repo.set_candidate(s, uid, display_name="C", title="Python Dev",
                             about="x", roles=["python"], levels=["senior"],
                             frequency="instant")


async def _vac(s, ext: str, *, title=None) -> int:
    v = await repo.insert_parsed_vacancy(
        s, make_pv(external_id=ext, title=title))
    await repo.decide_vacancy(s, v.id, True, 1)
    await s.flush()
    return v.id


async def _like(s, uid: int, vid: int, *, minutes_ago: float = 0) -> None:
    from app.models import VacancyLike

    like = VacancyLike(user_id=uid, vacancy_id=vid)
    s.add(like)
    await s.flush()
    if minutes_ago:
        like.created_at = utcnow() - timedelta(minutes=minutes_ago)


class TestLikedRepo:
    async def test_order_by_like_time_desc(self, session):
        """Последний лайк — сверху."""
        async with session:
            await _mk_candidate(session, UID)
            v1 = await _vac(session, "tg:l/1")
            v2 = await _vac(session, "tg:l/2")
            v3 = await _vac(session, "tg:l/3")
            await _like(session, UID, v1, minutes_ago=30)
            await _like(session, UID, v2, minutes_ago=20)
            await _like(session, UID, v3, minutes_ago=10)
            await session.commit()
        vacs, total = await repo.liked_vacancies(
            session, UID, limit=10, offset=0)
        assert total == 3
        assert [v.id for v in vacs] == [v3, v2, v1]

    async def test_hidden_and_closed_not_shown(self, session):
        async with session:
            await _mk_candidate(session, UID)
            ok = await _vac(session, "tg:l/ok")
            hid = await _vac(session, "tg:l/hid")
            clo = await _vac(session, "tg:l/clo")
            v_hid = await repo.get_vacancy(session, hid)
            v_hid.status = "hidden"
            v_clo = await repo.get_vacancy(session, clo)
            v_clo.status = "closed"
            await _like(session, UID, ok)
            await _like(session, UID, hid)
            await _like(session, UID, clo)
            await session.commit()
        vacs, total = await repo.liked_vacancies(
            session, UID, limit=10, offset=0)
        assert total == 1
        assert [v.id for v in vacs] == [ok]

    async def test_only_own_likes(self, session):
        """Чужие лайки не видны."""
        async with session:
            await _mk_candidate(session, UID)
            await _mk_candidate(session, OTHER)
            mine = await _vac(session, "tg:l/mine")
            theirs = await _vac(session, "tg:l/theirs")
            await _like(session, UID, mine)
            await _like(session, OTHER, theirs)
            await session.commit()
        vacs, total = await repo.liked_vacancies(
            session, UID, limit=10, offset=0)
        assert total == 1
        assert [v.id for v in vacs] == [mine]

    async def test_pagination(self, session):
        async with session:
            await _mk_candidate(session, UID)
            ids = []
            for i in range(7):
                vid = await _vac(session, f"tg:l/p{i}")
                await _like(session, UID, vid, minutes_ago=i)
                ids.append(vid)
            await session.commit()
        # порядок: свежий лайк сверху — ids по убыванию «свежести»
        p0, total = await repo.liked_vacancies(session, UID, limit=PAGE,
                                               offset=0)
        p1, total2 = await repo.liked_vacancies(session, UID, limit=PAGE,
                                                offset=PAGE)
        assert total == total2 == 7
        assert len(p0) == PAGE and len(p1) == 2
        assert {v.id for v in p0}.isdisjoint({v.id for v in p1})


class TestLikedHandlers:
    async def _seed(self, sessions, n=2):
        async with sessions() as s:
            await _mk_candidate(s, UID)
            await _mk_candidate(s, OTHER)
            ids = []
            for i in range(n):
                vid = await _vac(s, f"tg:l/h{i}")
                await _like(s, UID, vid, minutes_ago=i)
                ids.append(vid)
            await s.commit()
        return ids

    async def test_command_shows_liked_cards(self, env, sessions):
        await self._seed(sessions)
        await feed(env, upd(1, message=msg("/liked", UID)))
        cards = [t for t in tgmock.sent_texts(env.main_bot)
                 if "Senior Python Developer" in t]
        assert len(cards) == 2
        assert any("Понравившихся вакансий" not in t
                   for t in tgmock.sent_texts(env.main_bot))  # без пагинации
        # карточки НЕ пишутся в sent_vacancies
        async with sessions() as s:
            assert (await s.scalars(select(SentVacancy))).all() == []

    async def test_empty_shows_hint(self, env, sessions):
        async with sessions() as s:
            await _mk_candidate(s, UID)
            await s.commit()
        await feed(env, upd(1, message=msg("/liked", UID)))
        assert any(texts.LIKED_EMPTY in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_callback_pagination(self, env, sessions):
        await self._seed(sessions, n=7)
        await feed(env, upd(1, callback_query=cbq("lkd:0", UID)))
        page0 = [t for t in tgmock.sent_texts(env.main_bot)
                 if "Senior Python Developer" in t]
        assert len(page0) == PAGE
        assert any("Понравившихся вакансий: 7" in t
                   for t in tgmock.sent_texts(env.main_bot))
        await feed(env, upd(2, callback_query=cbq(f"lkd:{PAGE}", UID)))
        page1 = [t for t in tgmock.sent_texts(env.main_bot)
                 if "Senior Python Developer" in t][PAGE:]
        assert len(page1) == 2
        assert any("Это все понравившиеся вакансии." in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_other_users_likes_invisible(self, env, sessions):
        """Пользователь 43 не видит лайки пользователя 42."""
        async with sessions() as s:
            await _mk_candidate(s, UID)
            await _mk_candidate(s, OTHER)
            await repo.set_verified(s, OTHER)  # middleware пустит без примера
            vid = await _vac(s, "tg:l/only")
            await _like(s, UID, vid)
            await s.commit()
        await feed(env, upd(1, message=msg("/liked", OTHER)))
        assert any(texts.LIKED_EMPTY in t
                   for t in tgmock.sent_texts(env.main_bot))
