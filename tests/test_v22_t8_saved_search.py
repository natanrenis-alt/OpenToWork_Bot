"""v2.2 T8: подписки на поисковые запросы (/find → «Следить»).

SavedSearch: лимит SAVED_SEARCH_MAX, дубликат, удаление. Кнопка в
выдаче /find (хеш в callback_data, запрос в FSM). Доставка
saved_search_tick: совпавшая вакансия доезжает via='search', повторно
профильная доставка не дублирует, дневной лимит общий с инстантом,
заблокированный не получает. _send_booked вынесен из
_deliver_instant_to_user — существующие тесты доставки зелёные.
"""
from datetime import timedelta

import pytest

from app import repo, texts
from app.distribution import (
    _INSTANT_FAILS, instant_delivery_tick, saved_search_tick,
)
from app.models import SentVacancy, utcnow
from tests import tgmock
from tests.conftest import feed, set_state
from tests.tgmock import cbq, msg, upd
from tests.test_block_a import markup_datas
from tests.test_repo import make_pv


@pytest.fixture(autouse=True)
def _clean_fails():
    _INSTANT_FAILS.clear()
    yield
    _INSTANT_FAILS.clear()


@pytest.fixture(autouse=True)
def fast_sleep(monkeypatch):
    async def _sleep(_delay, *args, **kwargs):
        return None
    monkeypatch.setattr("app.distribution.asyncio.sleep", _sleep)


async def _mk_user(s, uid: int, **kw):
    await repo.upsert_user(s, uid, f"u{uid}")
    fields = dict(display_name=f"C{uid}", roles=["python"],
                  levels=["senior"], frequency="instant")
    fields.update(kw)
    await repo.set_candidate(s, uid, **fields)


async def _approved_vacancy(s, external_id: str, title: str,
                            description: str = "") -> int:
    v = await repo.insert_parsed_vacancy(
        s, make_pv(external_id=external_id, title=title))
    v.description = description or f"{title} body"
    await repo.decide_vacancy(s, v.id, True, 1)
    # v1.7 T5: anchor среза усекается до секунд — одобрение в последнюю долю
    # секунды не попадает в выдачу; сдвигаем назад, как «давно одобренную»
    v.approved_at = utcnow() - timedelta(seconds=2)
    await s.commit()
    return v.id


class TestRepoSavedSearch:
    async def test_add_and_limit(self, session):
        await repo.upsert_user(session, 42, "u42")
        for i in range(5):
            assert await repo.add_saved_search(
                session, 42, f"python remote {i}", 5) == "ok"
        # лимит исчерпан
        assert await repo.add_saved_search(
            session, 42, "java", 5) == "limit"
        # дубль уже существующей подписки — понятнее «уже отслеживаете»,
        # даже когда лимит исчерпан
        assert await repo.add_saved_search(
            session, 42, "python remote 1", 5) == "dup"

    async def test_list_and_delete(self, session):
        await repo.upsert_user(session, 42, "u42")
        await repo.add_saved_search(session, 42, "python", 5)
        await repo.add_saved_search(session, 42, "rust gamedev", 5)
        subs = await repo.list_saved_searches(session, 42)
        assert [ss.query for ss in subs] == ["python", "rust gamedev"]
        assert await repo.delete_saved_search(session, 42, subs[0].id) is True
        # чужую подписку удалить нельзя
        await repo.upsert_user(session, 43, "u43")
        assert await repo.delete_saved_search(session, 43, subs[1].id) is False
        assert len(await repo.list_saved_searches(session, 42)) == 1

    async def test_subscribers_filter(self, session):
        """Только активные кандидаты без блокировок."""
        await repo.upsert_user(session, 42, "u42")
        await repo.upsert_user(session, 43, "u43")
        await repo.upsert_user(session, 44, "u44")
        await repo.upsert_user(session, 45, "u45")
        await _mk_user_and_search(session, 42)                      # активен
        await _mk_user_and_search(session, 43, active=False)        # деактивирован
        await _mk_user_and_search(session, 44)                      # blocked
        await _mk_user_and_search(session, 45)                      # banned
        from app import repo as r
        u44 = await r.get_user(session, 44)
        u44.blocked = True
        u45 = await r.get_user(session, 45)
        u45.banned = True
        await session.commit()
        subs = await repo.saved_search_subscribers(session)
        assert [uid for uid, _q in subs] == [42]


async def _mk_user_and_search(s, uid, **kw):
    await repo.set_candidate(s, uid, display_name=f"C{uid}",
                             roles=["python"], levels=["senior"],
                             frequency="instant", **kw)
    await repo.add_saved_search(s, uid, "python", 5)


class TestFollowButton:
    async def test_find_output_has_follow_button(self, env, sessions):
        """/find выдаёт кнопку «Следить за запросом» с хешем в callback."""
        await _approved_vacancy_by_title(sessions)
        await feed(env, upd(1, message=msg("/find", 42)))
        await feed(env, upd(2, message=msg("python remote", 42)))
        datas = markup_datas(env.main_bot)
        assert any(d.startswith("ss:add:") for d in datas)

    async def test_add_via_button(self, env, sessions):
        await _approved_vacancy_by_title(sessions)
        await feed(env, upd(1, message=msg("/find", 42)))
        await feed(env, upd(2, message=msg("python remote", 42)))
        datas = [d for d in markup_datas(env.main_bot)
                 if d.startswith("ss:add:")]
        await feed(env, upd(3, callback_query=cbq(datas[0], 42)))
        async with sessions() as s:
            subs = await repo.list_saved_searches(s, 42)
        assert len(subs) == 1
        assert subs[0].query == "python remote"
        assert any("Подписка сохранена" in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_duplicate_alert(self, env, sessions):
        from aiogram.methods import AnswerCallbackQuery

        await _approved_vacancy_by_title(sessions)
        await feed(env, upd(1, message=msg("/find", 42)))
        await feed(env, upd(2, message=msg("python remote", 42)))
        datas = [d for d in markup_datas(env.main_bot)
                 if d.startswith("ss:add:")]
        await feed(env, upd(3, callback_query=cbq(datas[0], 42)))
        # тот же запрос снова — алерт «Уже отслеживаете»
        await feed(env, upd(4, message=msg("/find", 42)))
        await feed(env, upd(5, message=msg("python remote", 42)))
        await feed(env, upd(6, callback_query=cbq(datas[0], 42)))
        alerts = [c.text or "" for c in tgmock.calls_of(
            env.main_bot, AnswerCallbackQuery)]
        assert any("Уже отслеживаете" in t for t in alerts)

    async def test_limit_alert(self, env, sessions):
        from aiogram.methods import AnswerCallbackQuery
        from dataclasses import replace

        env.ctx.cfg = replace(env.ctx.cfg, saved_search_max=1)
        await _approved_vacancy_by_title(sessions)
        await feed(env, upd(1, message=msg("/find", 42)))
        await feed(env, upd(2, message=msg("python remote", 42)))
        datas = [d for d in markup_datas(env.main_bot)
                 if d.startswith("ss:add:")]
        await feed(env, upd(3, callback_query=cbq(datas[0], 42)))
        # другой запрос — лимит
        await feed(env, upd(4, message=msg("/find", 42)))
        await feed(env, upd(5, message=msg("remote гибкий", 42)))
        datas2 = [d for d in markup_datas(env.main_bot)
                  if d.startswith("ss:add:") and d not in datas]
        assert datas2, "кнопка второго запроса не пришла"
        await feed(env, upd(7, callback_query=cbq(datas2[0], 42)))
        alerts = [c.text or "" for c in tgmock.calls_of(
            env.main_bot, AnswerCallbackQuery)]
        assert any("Максимум 1 подписок" in t for t in alerts)

    async def test_subs_screen_and_delete(self, env, sessions):
        await _approved_vacancy_by_title(sessions)
        await feed(env, upd(1, message=msg("/find", 42)))
        await feed(env, upd(2, message=msg("python remote", 42)))
        datas = [d for d in markup_datas(env.main_bot)
                 if d.startswith("ss:add:")]
        await feed(env, upd(3, callback_query=cbq(datas[0], 42)))
        # /subs — список с корзинами
        await feed(env, upd(4, message=msg("/subs", 42)))
        assert any(texts.SS_LIST_TITLE in t
                   for t in tgmock.sent_texts(env.main_bot))
        assert any(d.startswith("ss:del:") for d in markup_datas(env.main_bot))
        # удаление
        async with sessions() as s:
            subs = await repo.list_saved_searches(s, 42)
        await feed(env, upd(5, callback_query=cbq(f"ss:del:{subs[0].id}", 42)))
        assert any("удалена" in t for t in tgmock.sent_texts(env.main_bot))
        async with sessions() as s:
            assert await repo.list_saved_searches(s, 42) == []

    async def test_stale_hash_alert(self, env, sessions):
        """Хеш есть, запроса в FSM нет (сброшен) — алерт «введите заново»."""
        from aiogram.methods import AnswerCallbackQuery

        await _approved_vacancy_by_title(sessions)
        await set_state(env, 42, None, {"ss_map": {}})  # пустая карта
        await feed(env, upd(1, callback_query=cbq("ss:add:deadbeef", 42)))
        alerts = [c.text or "" for c in tgmock.calls_of(
            env.main_bot, AnswerCallbackQuery)]
        assert any("устарел" in t for t in alerts)


async def _approved_vacancy_by_title(sessions, title="Senior Python Developer",
                                     external_id="tg:ss/1") -> int:
    async with sessions() as s:
        await repo.upsert_user(s, 42, "u42")
        await repo.set_candidate(s, 42, display_name="C", roles=["qa"],
                                 levels=["senior"], frequency="instant")
        return await _approved_vacancy(
            s, external_id, title,
            description="Remote команда, python стек, гибкий график")


class TestSavedSearchDelivery:
    async def test_matched_vacancy_delivered_via_search(self, env, sessions):
        """Совпавшая по словам запроса вакансия доезжает via='search'."""
        async with sessions() as s:
            await _mk_user(s, 42, roles=["qa"])  # роли НЕ матчат вакансию
            await repo.add_saved_search(s, 42, "python разработчик", 5)
            vid = await _approved_vacancy(
                s, "tg:ss/d1", "Senior Python Developer",
                description="Ищем python разработчик в команду")
        sent = await saved_search_tick(env.ctx, await _recent(env))
        assert sent == 1
        async with sessions() as s:
            rows = (await s.execute(
                __import__("sqlalchemy").select(SentVacancy).where(
                    SentVacancy.user_id == 42, SentVacancy.vacancy_id == vid)
            )).scalars().all()
        assert rows and rows[0].via == "search"

    async def test_no_delivery_without_full_match(self, env, sessions):
        """Не все слова запроса входят — не доставляем."""
        async with sessions() as s:
            await _mk_user(s, 42, roles=["qa"])
            await repo.add_saved_search(s, 42, "python rust", 5)
            await _approved_vacancy(s, "tg:ss/d2", "Senior Python Developer",
                                    description="Только python")
        assert await saved_search_tick(env.ctx, await _recent(env)) == 0

    async def test_no_dup_with_profile_delivery(self, env, sessions):
        """Вакансия, уже отправленная по профилю, повторно не идёт."""
        async with sessions() as s:
            await _mk_user(s, 42, roles=["python"])  # профиль матчит
            await repo.add_saved_search(s, 42, "python", 5)
            await _approved_vacancy(s, "tg:ss/d3", "Senior Python Developer")
        # полный тик: профильная доставка + подписки в одном тике
        sent = await instant_delivery_tick(env.ctx)
        assert sent == 1
        async with sessions() as s:
            rows = (await s.execute(
                __import__("sqlalchemy").select(SentVacancy).where(
                    SentVacancy.user_id == 42))).scalars().all()
        assert len(rows) == 1
        assert rows[0].via == "instant"
        # второй тик ничего не дублирует
        assert await instant_delivery_tick(env.ctx) == 0

    async def test_daily_limit_shared_with_instant(self, env, sessions):
        """Дневной лимит INSTANT_MAX_PER_DAY общий: исчерпав его инстантом,
        по подписке вакансии не идут."""
        async with sessions() as s:
            await _mk_user(s, 42, roles=["python"])
            await repo.add_saved_search(s, 42, "python", 5)
            # вторая вакансия — только под подписку (другие роли)
            await _approved_vacancy(s, "tg:ss/d4", "Senior Python Developer")
            await _approved_vacancy(
                s, "tg:ss/d5", "Python Team Lead Q",
                description="python word here")
        # первая доставка по профилю съедает дневной лимит (default 15 → 1)
        from dataclasses import replace
        env.ctx.cfg = replace(env.ctx.cfg, instant_max_per_day=1)
        await instant_delivery_tick(env.ctx)
        async with sessions() as s:
            rows = (await s.execute(
                __import__("sqlalchemy").select(SentVacancy).where(
                    SentVacancy.user_id == 42))).scalars().all()
        assert len(rows) == 1  # лимит: только первая
        # отдельный тик подписок тоже не проходит (лимит общий)
        async with sessions() as s:
            recent = await _recent(env)
        assert await saved_search_tick(env.ctx, recent) == 0

    async def test_blocked_user_skipped(self, env, sessions):
        """Заблокированный пользователь не получает доставки по подписке."""
        async with sessions() as s:
            await _mk_user(s, 42, roles=["qa"])
            u = await repo.get_user(s, 42)
            u.blocked = True
            await repo.add_saved_search(s, 42, "python", 5)
            await _approved_vacancy(s, "tg:ss/d6", "Senior Python Developer",
                                    description="python team")
            await s.commit()
        assert await saved_search_tick(env.ctx, await _recent(env)) == 0

    async def test_gate_denies_delivery(self, env, sessions, monkeypatch):
        """Отписавшийся от канала (гейт) не получает доставку по подписке."""
        async def _denies(ctx, uid):
            return True
        monkeypatch.setattr("app.distribution.gate_denies", _denies)
        async with sessions() as s:
            await _mk_user(s, 42, roles=["qa"])
            await repo.add_saved_search(s, 42, "python", 5)
            await _approved_vacancy(s, "tg:ss/d7", "Senior Python Developer",
                                    description="python team")
        assert await saved_search_tick(env.ctx, await _recent(env)) == 0

    async def test_via_column_fits_search(self):
        """SentVacancy.via вмещает 'search' (String(16))."""
        from app.models import SentVacancy as SV
        assert SV.via.type.length >= len("search")
        assert SV.via.type.length >= len("instant")


async def _recent(env, hours: float = 1.0) -> list:
    """Свежие одобренные вакансии — как выбирает instant_delivery_tick."""
    from sqlalchemy import select
    from app.models import Vacancy
    async with env.sessions() as s:
        return list(await s.scalars(
            select(Vacancy).where(
                Vacancy.status == "approved",
                Vacancy.approved_at >= utcnow() - timedelta(hours=hours))
            .order_by(Vacancy.approved_at.desc())))
