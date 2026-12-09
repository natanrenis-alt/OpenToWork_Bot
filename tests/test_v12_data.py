"""Блок F (v1.2): защита данных кандидатов.

F1 — CV и видео тратят очки дневного бюджета (повтор в тот же день
бесплатен); F2 — новые рекрутеры активируются только админом через
предложку; F3 — видимость рекрутерам (searchable) отделена от участия
в подборе (active): скрыться можно без потери ленты вакансий.
"""
from __future__ import annotations

from aiogram.methods import (
    AnswerCallbackQuery, SendDocument, SendVideo, SendMessage,
)
from sqlalchemy import select

from app import repo
from app import texts
from app.handlers.recruiter import RecW, Search
from app.models import CandidateProfile
from app.runner import build_admin_dispatcher
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd

ADMIN = 8111750343


async def _mk_recruiter(s, uid: int = 42, *, active: bool = True):
    """Рекрутер напрямую через repo (минуя визард) — как в старых тестах."""
    await repo.upsert_user(s, uid, f"rec{uid}", "Рекрутер")
    await repo.set_verified(s, uid)
    await repo.set_recruiter(s, uid, display_name=f"R{uid}",
                             contact=f"@rec{uid}", active=active)


async def _mk_candidate(s, uid: int = 77, *, searchable: bool = True,
                        active: bool = True):
    await repo.upsert_user(s, uid, f"cand{uid}", "Кандидат")
    await repo.set_verified(s, uid)
    await repo.set_candidate(
        s, uid, display_name=f"C{uid}", title="Python Dev", about="опыт 5 лет",
        roles=["python"], levels=["senior"], cv_file_id=f"doc-{uid}",
        video_file_id=f"vid-{uid}", searchable=searchable, active=active)


async def _points(sessions, uid: int = 42) -> int:
    async with sessions() as s:
        return await repo.search_shown_today(s, uid)


# ---------------------------------------------------------------- F1: бюджет CV/видео

class TestMediaBudget:
    async def test_cv_costs_points(self, env, sessions):
        """Выгрузка CV списывает SEARCH_CV_COST очков дневного бюджета."""
        async with sessions() as s:
            await _mk_recruiter(s)
            await _mk_candidate(s)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("cv:77", 42)))
        assert tgmock.calls_of(env.main_bot, SendDocument)
        assert await _points(sessions) == env.ctx.cfg.search_cv_cost

    async def test_cv_repeat_same_day_free(self, env, sessions):
        """Повторная выгрузка того же CV тому же рекрутеру — бесплатно."""
        async with sessions() as s:
            await _mk_recruiter(s)
            await _mk_candidate(s)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("cv:77", 42)))
        await feed(env, upd(2, callback_query=cbq("cv:77", 42)))
        assert len(tgmock.calls_of(env.main_bot, SendDocument)) == 2
        assert await _points(sessions) == env.ctx.cfg.search_cv_cost

    async def test_video_costs_points(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s)
            await _mk_candidate(s)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("vid:77", 42)))
        assert tgmock.calls_of(env.main_bot, SendVideo)
        assert await _points(sessions) == env.ctx.cfg.search_video_cost

    async def test_different_candidates_charge_separately(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s)
            await _mk_candidate(s, 77)
            await _mk_candidate(s, 78)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("cv:77", 42)))
        await feed(env, upd(2, callback_query=cbq("cv:78", 42)))
        assert await _points(sessions) == 2 * env.ctx.cfg.search_cv_cost

    async def test_low_budget_refuses_cv_but_allows_video(self, env, sessions):
        """Осталось 2 очка: CV (3 очка) отказом, видео (2) — проходит;
        после исчерпания бюджет и видео отказом."""
        async with sessions() as s:
            await _mk_recruiter(s)
            await _mk_candidate(s, 77)
            await _mk_candidate(s, 78)
            await repo.bump_search_counter(s, 42, 148)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("cv:77", 42)))
        assert not tgmock.calls_of(env.main_bot, SendDocument)
        answers = [c.text or "" for c in
                   tgmock.calls_of(env.main_bot, AnswerCallbackQuery)]
        assert "осталось 2" in "\n".join(answers)
        assert await _points(sessions) == 148
        # видео ещё влезает: 148 + 2 = 150
        await feed(env, upd(2, callback_query=cbq("vid:77", 42)))
        assert tgmock.calls_of(env.main_bot, SendVideo)
        assert await _points(sessions) == 150
        # бюджет исчерпан: видео другого кандидата больше не даётся
        await feed(env, upd(3, callback_query=cbq("vid:78", 42)))
        assert len(tgmock.calls_of(env.main_bot, SendVideo)) == 1

    async def test_admin_unlimited(self, env, sessions):
        async with sessions() as s:
            await _mk_candidate(s)
            await repo.bump_search_counter(s, ADMIN, 150)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("cv:77", ADMIN)))
        assert tgmock.calls_of(env.main_bot, SendDocument)
        assert await _points(sessions, ADMIN) == 150


# ---------------------------------------------------------------- F2: модерация рекрутеров

async def _drive_rec_wizard(env, uid: int = 42) -> None:
    await feed(env, upd(1, callback_query=cbq("role:rec", uid)))
    assert await get_state(env, uid) == RecW.name.state
    await feed(env, upd(2, message=msg("Натан", uid)))
    await feed(env, upd(3, message=msg("Acme", uid)))
    await feed(env, upd(4, message=msg("/skip", uid)))  # about
    await feed(env, upd(5, message=msg("@anna_hr", uid)))  # contact → готово


class TestRecruiterModeration:
    async def test_new_recruiter_waits_moderation(self, env, sessions):
        """Визард создаёт НЕактивный профиль и шлёт админу карточку."""
        await _drive_rec_wizard(env)
        texts_sent = "\n".join(tgmock.sent_texts(env.main_bot))
        assert texts.REC_QUEUED in texts_sent
        async with sessions() as s:
            rec = await repo.get_recruiter(s, 42)
            assert rec is not None and rec.active is False
        # карточка в предложке с кнопками recmod
        cards = [c for c in tgmock.calls_of(env.admin_bot, SendMessage)
                 if "ждёт активации" in (c.text or "")]
        assert cards
        kbs = [m.reply_markup for m in cards if m.reply_markup]
        datas = [b.callback_data for kb in kbs for row in kb.inline_keyboard
                 for b in row]
        assert "recmod:42:ok" in datas and "recmod:42:no" in datas

    async def test_admin_profile_active_immediately(self, env, sessions):
        """Админ — доверенный: профиль сразу активный, карточки нет."""
        await _drive_rec_wizard(env, ADMIN)
        async with sessions() as s:
            rec = await repo.get_recruiter(s, ADMIN)
            assert rec is not None and rec.active is True
        assert not [c for c in tgmock.calls_of(env.admin_bot, SendMessage)
                    if "ждёт активации" in (c.text or "")]

    async def test_existing_profile_no_remoderation(self, env, sessions):
        """Существующий активный профиль: роль:rec показывает меню редактирования,
        активация сохраняется, карточки модерации нет."""
        async with sessions() as s:
            await _mk_recruiter(s, active=True)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("role:rec", 42)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert texts.PROFILE_EXISTS_REC in joined
        assert not [c for c in tgmock.calls_of(env.admin_bot, SendMessage)
                    if "ждёт активации" in (c.text or "")]
        async with sessions() as s:
            rec = await repo.get_recruiter(s, 42)
            assert rec.active is True

    async def test_recmod_ok_activates_and_notifies(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, active=False)
            await s.commit()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq("recmod:42:ok", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            rec = await repo.get_recruiter(s, 42)
            assert rec.active is True
        assert texts.REC_ACTIVATED in "\n".join(tgmock.sent_texts(env.main_bot))

    async def test_recmod_no_denies(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, active=False)
            await s.commit()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq("recmod:42:no", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            rec = await repo.get_recruiter(s, 42)
            assert rec.active is False
        assert texts.REC_DENIED in "\n".join(tgmock.sent_texts(env.main_bot))

    async def test_recmod_by_non_admin_denied(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, active=False)
            await s.commit()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq("recmod:42:ok", 99,
                                  message=msg("card", 99))))
        async with sessions() as s:
            rec = await repo.get_recruiter(s, 42)
            assert rec.active is False

    async def test_pending_recruiter_cannot_search(self, env, sessions):
        """/search для ожидающего модерацию — отказ, состояние не ставится."""
        async with sessions() as s:
            await _mk_recruiter(s, active=False)
            await s.commit()
        await feed(env, upd(1, message=msg("/search", 42)))
        assert texts.REC_PENDING in "\n".join(tgmock.sent_texts(env.main_bot))
        assert await get_state(env, 42) is None

    async def test_pending_recruiter_cannot_post(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, active=False)
            await s.commit()
        await feed(env, upd(1, message=msg("/post", 42)))
        assert texts.REC_PENDING in "\n".join(tgmock.sent_texts(env.main_bot))
        assert await get_state(env, 42) is None

    async def test_active_recruiter_search_ok(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, active=True)
            await s.commit()
        await feed(env, upd(1, message=msg("/search", 42)))
        assert await get_state(env, 42) == Search.query.state

    async def test_pending_recruiter_cv_blocked(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, active=False)
            await _mk_candidate(s)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("cv:77", 42)))
        assert not tgmock.calls_of(env.main_bot, SendDocument)
        assert await _points(sessions) == 0


# ---------------------------------------------------------------- F3: searchable

class TestSearchable:
    async def test_search_excludes_hidden(self, sessions):
        async with sessions() as s:
            await _mk_candidate(s, 77, searchable=False)
            await _mk_candidate(s, 78, searchable=True)
            await s.commit()
            found = await repo.search_candidates(s, ["python"])
        assert [c.user_id for c in found] == [78]

    async def test_instant_still_delivers_to_hidden(self, sessions):
        """Скрытие от рекрутеров НЕ отключает ленту: candidates_for_instant
        фильтрует по active, а не по searchable."""
        async with sessions() as s:
            await _mk_candidate(s, 77, searchable=False)
            await s.commit()
            cands = await repo.candidates_for_instant(s)
        assert [c.user_id for c in cands] == [77]

    async def test_instant_query_is_light(self, sessions, engine):
        """v1.4: candidates_for_instant тянет только колонки матчинга
        (user_id/roles/levels/want_all) — SQL не выбирает about и прочие
        тяжёлые поля профиля, строка приходит лёгким InstantCandidate."""
        from sqlalchemy import event

        from app.repo import InstantCandidate

        async with sessions() as s:
            await _mk_candidate(s, 77)
            await _mk_candidate(s, 78, searchable=True)
            await s.commit()

        stmts: list[str] = []

        def _catch(conn, cursor, statement, parameters, context, executemany):
            stmts.append(statement)

        event.listen(engine.sync_engine, "before_cursor_execute", _catch)
        try:
            async with sessions() as s:
                cands = await repo.candidates_for_instant(s)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _catch)

        assert {c.user_id for c in cands} == {77, 78}
        assert all(isinstance(c, InstantCandidate) for c in cands)
        # у лёгкой строки нет тяжёлых полей профиля
        assert all(not hasattr(c, "about") for c in cands)
        # и SQL их тоже не выбирает (about до 4000 символов, title, links…)
        sel = [q for q in stmts if q.lstrip().upper().startswith("SELECT")]
        assert sel, "ожидали SELECT от candidates_for_instant"
        low = " ".join(sel).lower()
        assert "about" not in low
        assert "links" not in low
        # данные матчинга на месте и корректны — все 6 колонок,
        # включая фильтры v1.4 (формат работы и «только с зарплатой»)
        c77 = next(c for c in cands if c.user_id == 77)
        assert c77.roles == ["python"] and c77.levels == ["senior"]
        assert c77.want_all is False
        assert c77.work_formats == []
        assert c77.only_with_salary is False

    async def test_vis_toggle_roundtrip(self, env, sessions):
        async with sessions() as s:
            await _mk_candidate(s, 77)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("vis:toggle", 77)))
        texts_sent = "\n".join(tgmock.sent_texts(env.main_bot))
        assert texts.SEARCHABLE_OFF in texts_sent
        async with sessions() as s:
            c = await repo.get_candidate(s, 77)
            assert c.searchable is False and c.active is True
        await feed(env, upd(2, callback_query=cbq("vis:toggle", 77)))
        assert texts.SEARCHABLE_ON in "\n".join(tgmock.sent_texts(env.main_bot))
        async with sessions() as s:
            c = await repo.get_candidate(s, 77)
            assert c.searchable is True

    async def test_settings_button_reflects_state(self, env, sessions):
        from app.keyboards import settings_kb

        kb_on = settings_kb(has_cand=True, has_rec=False, cand_searchable=True)
        kb_off = settings_kb(has_cand=True, has_rec=False, cand_searchable=False)
        datas_on = [b.callback_data for row in kb_on.inline_keyboard for b in row]
        assert "vis:toggle" in datas_on
        texts_off = [b.text for row in kb_off.inline_keyboard for b in row]
        assert any("Показать рекрутерам" in t for t in texts_off)

    async def test_hidden_candidate_cv_unavailable(self, env, sessions):
        """CV скрытой анкеты недоступно, даже если карточка осталась в чате."""
        async with sessions() as s:
            await _mk_recruiter(s)
            await _mk_candidate(s, 77, searchable=False)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("cv:77", 42)))
        assert not tgmock.calls_of(env.main_bot, SendDocument)

    async def test_favorites_exclude_hidden(self, sessions):
        async with sessions() as s:
            await _mk_recruiter(s)
            await _mk_candidate(s, 77)
            await repo.toggle_resume_like(s, 42, 77)
            await s.commit()
            assert len(await repo.my_favorites(s, 42)) == 1
            c = await repo.get_candidate(s, 77)
            c.searchable = False
            await s.commit()
            assert await repo.my_favorites(s, 42) == []

    async def test_video_of_hidden_unavailable(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s)
            await _mk_candidate(s, 77, searchable=False)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("vid:77", 42)))
        assert not tgmock.calls_of(env.main_bot, SendVideo)

    async def test_stats_counts_hidden(self, sessions):
        async with sessions() as s:
            await _mk_candidate(s, 77, searchable=False)
            await _mk_candidate(s, 78, searchable=True)
            await s.commit()
            stats = await repo.admin_stats(s)
        assert stats["candidates_hidden"] == 1


# ---------------------------------------------------------------- миграция/бэкфилл

class TestSearchableMigration:
    async def test_backfill_hides_previously_disabled(self, tmp_path):
        """Старые строки с active=0 получают searchable=0 (не всплывают в
        поиске после обновления). Повторный init_db маркер не трогает."""
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.db import init_db, make_engine
        from app.models import Base, KV

        url = f"sqlite+aiosqlite:///{tmp_path}/bf.db"
        engine = create_async_engine(url)
        # имитация состояния сразу после ADD COLUMN: схема есть, маркера нет
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncSession(engine) as s:
            s.add(CandidateProfile(user_id=1, display_name="old", title="t",
                                   about="a", active=False, searchable=True))
            s.add(CandidateProfile(user_id=2, display_name="on", title="t",
                                   about="a", active=True, searchable=True))
            await s.commit()
        await engine.dispose()

        engine2 = make_engine(url)
        await init_db(engine2)  # добавляет колонку? нет — бэкфилл по маркеру
        async with AsyncSession(engine2) as s:
            c1 = await s.get(CandidateProfile, 1)
            c2 = await s.get(CandidateProfile, 2)
            assert c1.searchable is False and c1.active is False
            assert c2.searchable is True
            marker = await s.scalar(select(KV.value).where(
                KV.key == "bf_searchable_done"))
            assert marker == "1"
            # чьё-то новое независимое решение переживает рестарт
            c2.searchable = False
            await s.commit()
        await engine2.dispose()

        engine3 = make_engine(url)
        await init_db(engine3)
        async with AsyncSession(engine3) as s:
            c2 = await s.get(CandidateProfile, 2)
            assert c2.searchable is False  # бэкфилл больше не срабатывает
        await engine3.dispose()
