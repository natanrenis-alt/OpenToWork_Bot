"""Блок B (v1.1): логика бота — instant-доставка, лайки, контакты,
дедуп вакансий рекрутера, модерация, автоскрытие hidden, баны, поиск,
карточки без teaser, роли при одобрении.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageReplyMarkup, SendMessage
from sqlalchemy import event, select

from app import repo
from app.adminbot import render_moderation_card
from app.cards import vacancy_card_html
from app.distribution import (
    _INSTANT_FAILS, instant_delivery_tick, send_candidate_card,
)
from app.models import ResumeLike, SeenExternalId, SentVacancy, Vacancy, utcnow
from app.runner import _detach_routers, build_admin_dispatcher
from tests import tgmock
from tests.conftest import feed, set_state
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

ADMIN = 8111750343


def bad_request_for(marker: str):
    """Заготовка: SendMessage с marker в тексте падает TelegramBadRequest."""

    def _make(bot, method):
        if isinstance(method, SendMessage) and marker in (method.text or ""):
            raise TelegramBadRequest(method=method,
                                     message="can't parse entities")
        return bot.session._default(bot, method)

    return _make


def _fast_ctx(env):
    cfg = env.ctx.cfg
    env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "send_delay": 0})
    return env.ctx


async def _mk_candidate(s, uid: int, name: str = "Python Dev",
                        frequency: str = "instant"):
    await repo.upsert_user(s, uid, f"u{uid}")
    await repo.set_verified(s, uid)
    await repo.set_candidate(s, uid, display_name=f"C{uid}", title=name,
                             about="x", roles=["python"], levels=["senior"],
                             frequency=frequency)


async def _mk_recruiter(s, uid: int, contact: str = "@rec_ru",
                        company: str = "Acme"):
    await repo.upsert_user(s, uid, f"rec{uid}")
    await repo.set_verified(s, uid)
    await repo.set_recruiter(s, uid, display_name=f"R{uid}", company=company,
                             contact=contact)


# ---------------------------------------------------------------- B1

@pytest.fixture(autouse=True)
def _clear_instant_fails():
    _INSTANT_FAILS.clear()
    yield
    _INSTANT_FAILS.clear()


class TestInstantDelivery:
    async def test_bad_request_marks_failed_after_3_ticks(self, env):
        """TelegramBadRequest не блокирует остальные вакансии; после 3
        неудач пара (user, vacancy) получает via='failed' и больше не
        пробуется (B1)."""
        async with env.sessions() as s:
            await _mk_candidate(s, 42)
            broken = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:x/1", title="BROKENMARKER Python Dev"))
            good = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:x/2", title="Good Python Dev"))
            await repo.decide_vacancy(s, broken.id, True, 1)
            await repo.decide_vacancy(s, good.id, True, 1)
            await s.commit()
        ctx = _fast_ctx(env)
        env.main_bot.session.results[SendMessage] = bad_request_for("BROKENMARKER")
        first = await instant_delivery_tick(ctx)
        assert first == 1  # сломанная не дошла, годная — доставлена
        await instant_delivery_tick(ctx)
        await instant_delivery_tick(ctx)
        attempts_after_3 = len(
            [c for c in tgmock.calls_of(env.main_bot, SendMessage)
             if "BROKENMARKER" in (c.text or "")])
        assert attempts_after_3 == 3  # каждый тик — ровно одна попытка
        # четвёртый тик: вакансия больше не пробуется
        await instant_delivery_tick(ctx)
        assert len([c for c in tgmock.calls_of(env.main_bot, SendMessage)
                    if "BROKENMARKER" in (c.text or "")]) == 3
        async with env.sessions() as s:
            row = await s.get(SentVacancy, (42, broken.id))
            assert row is not None and row.via == "failed"
            good_row = await s.get(SentVacancy, (42, good.id))
            assert good_row is not None and good_row.via == "instant"

    async def test_order_newest_first(self, env):
        """Свежие вакансии доставляются первыми (approved_at DESC)."""
        async with env.sessions() as s:
            await _mk_candidate(s, 42)
            older = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:o/1", title="Older Python Job"))
            newer = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:n/1", title="Newer Python Job"))
            await repo.decide_vacancy(s, older.id, True, 1)
            await s.commit()
            await asyncio.sleep(0.01)
            await repo.decide_vacancy(s, newer.id, True, 1)
            await s.commit()
        await instant_delivery_tick(_fast_ctx(env))
        texts = [c.text or "" for c in tgmock.calls_of(env.main_bot, SendMessage)]
        older_i = next(i for i, t in enumerate(texts) if "Older Python Job" in t)
        newer_i = next(i for i, t in enumerate(texts) if "Newer Python Job" in t)
        assert newer_i < older_i

    async def test_reservation_prevents_double_delivery(self, env,
                                                        monkeypatch):
        """Бронь до отправки: даже если батч-карта «уже отправлено» устарела
        (гонка тиков), IntegrityError на insert не даёт второй карточки."""
        async with env.sessions() as s:
            await _mk_candidate(s, 42)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:r/1", title="Race Python Job"))
            await repo.decide_vacancy(s, v.id, True, 1)
            await repo.add_sent(s, 42, v.id, "instant")  # «параллельный» тик
            await s.commit()

        async def _stale_map(s, user_ids, vacancy_ids):
            return {uid: set() for uid in user_ids}  # гонка: карты не видит

        monkeypatch.setattr(repo, "sent_map", _stale_map)
        delivered = await instant_delivery_tick(_fast_ctx(env))
        assert delivered == 0  # дубль пойман бронью
        async with env.sessions() as s:
            rows = (await s.execute(select(SentVacancy.vacancy_id).where(
                SentVacancy.user_id == 42))).all()
            assert rows == [(v.id,)]  # ровно одна строка

    async def test_sql_count_constant_with_candidates(self, env, engine):
        """Число SQL-запросов на тик не зависит от числа кандидатов (B1:
        батч-запросы вместо двух на каждого)."""
        async with env.sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:q/1", title="Query Python Job"))
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()

        async def _run(n, base):
            async with env.sessions() as s:
                for i in range(n):
                    uid = base + i
                    await _mk_candidate(s, uid)
                    await repo.add_sent(s, uid, v.id, "instant")
                await s.commit()
            stmts: list[str] = []

            def _count(conn, cursor, statement, parameters, context,
                       executemany):
                stmts.append(statement)

            event.listen(engine.sync_engine, "before_cursor_execute", _count)
            try:
                await instant_delivery_tick(_fast_ctx(env))
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute",
                             _count)
            return len(stmts)

        n20 = await _run(20, 1000)
        n40 = await _run(40, 2000)
        assert n20 == n40


# ---------------------------------------------------------------- B2

class TestResumeLikeNotify:
    async def _seed(self, sessions, cands=(42, 43)):
        async with sessions() as s:
            await _mk_recruiter(s, 50, contact="@rec_hr", company="Acme Ltd")
            for c in cands:
                await _mk_candidate(s, c, frequency="daily")
            await s.commit()

    async def test_first_like_notifies_once_with_button(self, env, sessions):
        await self._seed(sessions)
        await feed(env, upd(1, callback_query=cbq("liker:42", 50)))
        notes = [t for t in tgmock.sent_texts(env.main_bot)
                 if "понравился рекрутеру" in t]
        assert len(notes) == 1
        assert "Acme Ltd" in notes[0]
        markups = tgmock.sent_markups(env.main_bot)
        urls = [b.url for kb in markups
                for row in kb.inline_keyboard for b in row if b.url]
        assert "https://t.me/rec_hr" in urls

    async def test_unlike_relike_no_repeat(self, env, sessions):
        await self._seed(sessions)
        for _ in range(3):  # поставить → снять → поставить
            await feed(env, upd(1, callback_query=cbq("liker:42", 50)))
        notes = [t for t in tgmock.sent_texts(env.main_bot)
                 if "понравился рекрутеру" in t]
        assert len(notes) == 1
        async with sessions() as s:
            assert await s.get(ResumeLike, (50, 42)) is not None

    async def test_daily_limit_31st_like_silent(self, env, sessions):
        """31-й лайк за сутки (разные кандидаты): лайк сохранён, уведомления
        нет — RESUME_LIKE_NOTIFY_PER_DAY=30."""
        cands = tuple(range(600, 631))  # 31 кандидат
        await self._seed(sessions, cands=cands)
        for cid in cands:
            await feed(env, upd(1, callback_query=cbq(f"liker:{cid}", 50)))
        notes = [t for t in tgmock.sent_texts(env.main_bot)
                 if "понравился рекрутеру" in t]
        assert len(notes) == 30
        async with sessions() as s:
            assert await s.get(ResumeLike, (50, cands[-1])) is not None


# ---------------------------------------------------------------- B3 + B4

class TestCandidateCard:
    async def test_video_button_after_like(self, env, sessions):
        """После лайка кнопка видео не пропадает (B3)."""
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            await _mk_candidate(s, 42, frequency="daily")
            cand = await repo.get_candidate(s, 42)
            cand.video_file_id = "video-file-id"
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("liker:42", 50)))
        edits = tgmock.calls_of(env.main_bot, EditMessageReplyMarkup)
        assert edits, "клавиатура не пере редактировалась"
        datas = [b.callback_data for row in
                 edits[-1].reply_markup.inline_keyboard for b in row]
        assert "vid:42" in datas

    async def test_contact_url_no_username_tg_link(self, env, sessions):
        """Без username кнопка ведёт на tg://user?id=… (B4)."""
        async with sessions() as s:
            await repo.upsert_user(s, 77, "")  # без username, uid без фикстуры
            await repo.set_candidate(s, 77, display_name="C", title="Dev",
                                     about="x", contact="")
            await s.commit()
        async with sessions() as s:
            c = await repo.get_candidate(s, 77)
            user = await repo.get_user(s, 77)
            assert repo.candidate_contact_url(c, user) == "tg://user?id=77"
            await send_candidate_card(env.ctx.bot, s, 77, c, 50)
        urls = [b.url for kb in tgmock.sent_markups(env.main_bot)
                for row in kb.inline_keyboard for b in row if b.url]
        assert "tg://user?id=77" in urls

    async def test_username_change_updates_contact(self, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 42, "old_name")
            await repo.set_candidate(s, 42, display_name="C", title="Dev",
                                     about="x", contact="@old_name")
            await s.commit()
        async with sessions() as s:
            await repo.upsert_user(s, 42, "shiny_new")
            await s.commit()
        async with sessions() as s:
            c = await repo.get_candidate(s, 42)
            assert c.contact == "@shiny_new"

    async def test_manual_http_contact_preserved(self, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 42, "old_name")
            await repo.set_candidate(
                s, 42, display_name="C", title="Dev", about="x",
                contact="https://custom.link/cv")
            await s.commit()
        async with sessions() as s:
            await repo.upsert_user(s, 42, "shiny_new")
            await s.commit()
        async with sessions() as s:
            c = await repo.get_candidate(s, 42)
            user = await repo.get_user(s, 42)
            assert repo.candidate_contact_url(c, user) == "https://custom.link/cv"
            assert c.contact == "https://custom.link/cv"


# ---------------------------------------------------------------- B5

class TestRecruiterVacancyResubmit:
    async def test_reject_then_resubmit_same_recruiter(self, sessions):
        """Своя отклонённая вакансия — не дубликат: можно отправить заново."""
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            pv = make_pv(external_id="recruiter:50:aaaa",
                         title="Retry Dev", contact="@hr_50",
                         source="recruiter")
            v1 = await repo.insert_parsed_vacancy(s, pv, author_user_id=50)
            assert v1 is not None
            await repo.decide_vacancy(s, v1.id, False, 1, note="Спам")
            await s.commit()
        async with sessions() as s:
            pv2 = make_pv(external_id="recruiter:50:bbbb",
                          title="Retry Dev", contact="@hr_50",
                          source="recruiter")
            v2 = await repo.insert_parsed_vacancy(s, pv2, author_user_id=50)
            assert v2 is not None and v2.status == "pending"

    async def test_other_recruiter_live_dup_rejected(self, sessions):
        """Чужая живая (pending) вакансия — дубликат; живой дубликат
        объясняется текстом «уже опубликована или ждёт модерации»."""
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            await _mk_recruiter(s, 51)
            pv = make_pv(external_id="recruiter:50:cccc",
                         title="Shared Dev", contact="@hr_50",
                         source="recruiter")
            await repo.insert_parsed_vacancy(s, pv, author_user_id=50)
            await s.commit()
        async with sessions() as s:
            pv2 = make_pv(external_id="recruiter:51:dddd",
                          title="Shared Dev", contact="@hr_50",
                          source="recruiter")
            assert await repo.insert_parsed_vacancy(
                s, pv2, author_user_id=51) is None
            live = await repo.find_live_duplicate(s, pv2)
            assert live is not None and live.status == "pending"

    async def test_own_closed_vacancy_resubmittable(self, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            pv = make_pv(external_id="recruiter:50:eeee",
                         title="Closed Dev", contact="@hr_50",
                         source="recruiter")
            v1 = await repo.insert_parsed_vacancy(s, pv, author_user_id=50)
            await repo.decide_vacancy(s, v1.id, True, 1)
            await repo.close_recruiter_vacancy(s, 50, v1.id)
            await s.commit()
        async with sessions() as s:
            pv2 = make_pv(external_id="recruiter:50:ffff",
                          title="Closed Dev", contact="@hr_50",
                          source="recruiter")
            v2 = await repo.insert_parsed_vacancy(s, pv2, author_user_id=50)
            assert v2 is not None

    async def test_crc32_collision_no_conflict(self, sessions, monkeypatch):
        """Разные вакансии с «коллизией» crc32 (старая схема дала бы один
        external_id) больше не конфликтуют: id — uuid4 (B5)."""
        import zlib
        monkeypatch.setattr(zlib, "crc32", lambda *a, **k: 424242)
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            ids = []
            for n, title in enumerate(("First Dev", "Second Dev")):
                pv = make_pv(external_id=f"recruiter:50:uuid{n}",
                             title=title, contact=f"@hr_50_{n}",
                             source="recruiter")
                v = await repo.insert_parsed_vacancy(s, pv, author_user_id=50)
                assert v is not None
                ids.append(v.external_id)
            await s.commit()
        assert ids[0] != ids[1]


# ---------------------------------------------------------------- B6

class TestModerationContactCheck:
    def _vac(self, **kw):
        from app.models import Vacancy
        base = dict(source="recruiter", external_id="recruiter:1:abcd",
                    author_user_id=50, title="Dev", contact_kind="username",
                    contact_value="hr_x", contact_display="@hr_x",
                    contact_url="https://t.me/hr_x", roles=["python"],
                    status="pending", description="x" * 100,
                    posted_at=utcnow())
        base.update(kw)
        return Vacancy(**base)

    async def test_contact_mismatch_warns(self):
        v = self._vac()
        html = await render_moderation_card(v, "ivan_recruiter")
        assert "⚠️ контакт @hr_x ≠ username автора @ivan_recruiter" in html

    async def test_contact_match_no_warning(self):
        v = self._vac()
        html = await render_moderation_card(v, "hr_x")
        assert "≠ username автора" not in html

    async def test_no_author_no_warning(self):
        v = self._vac(author_user_id=None, source="channel:x")
        html = await render_moderation_card(v, "someone")
        assert "≠ username автора" not in html


class TestHirifyPass:
    def _worker(self, cfg, fake):
        from worker.main import Worker

        w = Worker(cfg, channel_pause=0)

        async def _client():
            return fake

        w._ensure_hirify_logged_in = _client  # type: ignore[method-assign]
        return w

    async def test_no_contacts_card_not_refetched(self, cfg, sessions):
        """Карточка без бесплатных контактов получает надгробие и не
        перезапрашивается вторым проходом (B6)."""
        from worker.hirify import Card, ContactsResult
        from worker.main import Worker

        card = Card(vacancy_id=77, slug="no-contacts", source="telegram",
                    title="Менеджер поддержки", tldr="Опыт от года")

        class Fake:
            def __init__(self):
                self.detail_calls = 0

            async def fetch_catalog(self, params):
                return [card]

            async def fetch_detail(self, slug):
                self.detail_calls += 1
                return {"clear_text": "Полный текст вакансии на русском " * 5}

            async def fetch_contacts(self, slug):
                return ContactsResult()

        async with sessions() as s:
            await repo.add_channel(s, "x")  # не влияет, просто сид
            await s.commit()

        w = Worker(cfg, channel_pause=0)
        fake = Fake()

        async def _client():
            return fake

        w._ensure_hirify_logged_in = _client  # type: ignore[method-assign]
        async with sessions() as s:
            await w.hirify_pass(s)
            await s.commit()
        assert fake.detail_calls == 1
        async with sessions() as s:
            assert await s.get(SeenExternalId, "hirify:77") is not None
            vacs = (await s.scalars(select(Vacancy.id).where(
                Vacancy.source == "hirify"))).all()
            assert vacs == []
        async with sessions() as s:
            await w.hirify_pass(s)
            await s.commit()
        assert fake.detail_calls == 1  # второй проход не дёргает детали

    async def test_duplicate_card_tombstoned_not_refetched(self, cfg, sessions,
                                                           monkeypatch):
        """Карточка-дубликат по fingerprint (строки hirify:<id> в БД нет)
        получает надгробие: fetch_detail/fetch_contacts ровно по одному
        разу за оба прохода (T2)."""
        from worker.hirify import Card, ContactsResult, TGContact
        from worker.main import Worker

        async def _no_sleep(sec):
            return None

        monkeypatch.setattr("worker.main.asyncio.sleep", _no_sleep)

        card = Card(vacancy_id=99, slug="dup-card", source="telegram",
                    title="Менеджер поддержки", tldr="Опыт от года",
                    created_at=utcnow().isoformat())
        detail_text = "Полный текст вакансии на русском " * 5

        class Fake:
            def __init__(self):
                self.detail_calls = 0
                self.contacts_calls = 0

            async def fetch_catalog(self, params):
                return [card]

            async def fetch_detail(self, slug):
                self.detail_calls += 1
                return {"clear_text": detail_text}

            async def fetch_contacts(self, slug):
                self.contacts_calls += 1
                return ContactsResult(contacts=(
                    TGContact("username", "hr_99", "@hr_99",
                              "https://t.me/hr_99", "reveal"),))

        # та же вакансия уже есть в БД из канала: тот же title/company +
        # текст деталей → тот же fingerprint, что даст card_to_parsed
        async with sessions() as s:
            from worker.hirify import card_to_parsed

            pv_dup = card_to_parsed(card, detail_text, ())
            pv_dup.source = "channel"
            pv_dup.external_id = "tg:channel/1"  # тот же контент, другой id
            await repo.insert_parsed_vacancy(s, pv_dup)
            await s.commit()

        w = Worker(cfg, channel_pause=0)
        fake = Fake()

        async def _client():
            return fake

        w._ensure_hirify_logged_in = _client  # type: ignore[method-assign]
        for _ in range(2):  # два прохода подряд
            async with sessions() as s:
                await w.hirify_pass(s)
                await s.commit()
        assert fake.detail_calls == 1    # T2: второй проход не дёргает детали
        assert fake.contacts_calls == 1
        async with sessions() as s:
            assert await s.get(SeenExternalId, "hirify:99") is not None
            # своей строки hirify:99 нет — дубликат вставлен не был
            assert await s.scalar(select(Vacancy.id).where(
                Vacancy.external_id == "hirify:99")) is None

    async def test_session_expired_retries_same_card(self, cfg, sessions):
        """Протухшая сессия + успешный перелогин → карточка обрабатывается в
        ТОМ ЖЕ проходе (B6)."""
        from worker.hirify import (
            Card, ContactsResult, HirifySessionExpired, TGContact,
        )
        from worker.main import Worker

        card = Card(vacancy_id=88, slug="expired", source="telegram",
                    title="Менеджер поддержки", tldr="Опыт от года")
        state = {"expired_once": False}

        class Fake:
            async def fetch_catalog(self, params):
                return [card]

            async def fetch_detail(self, slug):
                if not state["expired_once"]:
                    state["expired_once"] = True
                    raise HirifySessionExpired("detail: 401")
                return {"clear_text": "Полный текст вакансии на русском " * 5}

            async def fetch_contacts(self, slug):
                return ContactsResult(contacts=(
                    TGContact("username", "hr_88", "@hr_88",
                              "https://t.me/hr_88", "reveal"),))

        w = Worker(cfg, channel_pause=0)
        fake = Fake()

        async def _client():
            return fake

        async def _relogin(client):
            return True

        w._ensure_hirify_logged_in = _client  # type: ignore[method-assign]
        w._relogin = _relogin  # type: ignore[method-assign]
        async with sessions() as s:
            await w.hirify_pass(s)
            await s.commit()
        assert state["expired_once"]
        async with sessions() as s:
            v = await s.scalar(select(Vacancy).where(
                Vacancy.external_id == "hirify:88"))
            assert v is not None  # карточка обработана в том же проходе


# ---------------------------------------------------------------- B7

class TestAutohideHidden:
    async def _approved(self, sessions, author=None):
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id=f"tg:h/{v if (v := 0) is not None else 0}",
                           title="Autohide Dev"),
                author_user_id=author)
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
            return v.id

    async def _report(self, env, vid, uid):
        await feed(env, upd(uid, callback_query=cbq(f"repv:{vid}:spam", uid)))

    async def _verified(self, env, uids):
        async with env.sessions() as s:
            for uid in uids:
                await repo.upsert_user(s, uid, f"u{uid}")
                await repo.set_verified(s, uid)
            await s.commit()

    async def test_three_reports_hide_not_reject(self, env, sessions):
        vid = await self._approved(sessions)
        await self._verified(env, (43, 44))
        for uid in (42, 43, 44):
            await self._report(env, vid, uid)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "hidden"
            assert v.rejection_note == "авто: жалобы"
        # hidden не попадает в ленту
        async with sessions() as s:
            approved = (await s.scalars(select(Vacancy.id).where(
                Vacancy.status == "approved"))).all()
            assert vid not in approved

    async def test_author_report_not_counted(self, env, sessions):
        vid = await self._approved(sessions, author=99)
        await self._verified(env, (43, 44))
        # жалоба автора + двух других — порог 3 не достигнут
        for uid in (99, 43, 44):
            await self._report(env, vid, uid)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"

    async def test_restore_returns_to_feed_and_reports_reset(self, env,
                                                             sessions):
        vid = await self._approved(sessions, author=99)
        await self._verified(env, (43, 44, 45))
        for uid in (43, 44, 45):
            await self._report(env, vid, uid)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "hidden"
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"rest:{vid}", ADMIN,
                                  message=msg("alert", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"
        # повторные жалобы после возврата считаются с нуля: 2 < порога
        for uid in (43, 44):
            await self._report(env, vid, uid)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"

    async def test_non_admin_restore_denied(self, env, sessions):
        vid = await self._approved(sessions)
        await self._verified(env, (43, 44, 45))
        for uid in (43, 44, 45):
            await self._report(env, vid, uid)
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"rest:{vid}", 43,
                                  message=msg("alert", 43))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "hidden"  # не-админу отказано


# ---------------------------------------------------------------- B8

class TestBanClosesVacancies:
    async def test_ban_closes_and_deactivates(self, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            await _mk_candidate(s, 50, frequency="daily")
            v1 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:b/1", title="Ban Dev One"),
                author_user_id=50)
            v2 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:b/2", title="Ban Dev Two"),
                author_user_id=50)
            await repo.decide_vacancy(s, v1.id, True, 1)
            await repo.decide_vacancy(s, v2.id, False, 1)  # rejected — не трогаем
            await s.commit()
        async with sessions() as s:
            closed = await repo.set_banned(s, 50, True)
            assert closed == 1  # approved закрыт, rejected не считается
            await s.commit()
        async with sessions() as s:
            v1 = await repo.get_vacancy(s, v1.id)
            assert v1.status == "closed"
            v2 = await repo.get_vacancy(s, v2.id)
            assert v2.status == "rejected"
            c = await repo.get_candidate(s, 50)
            assert c.active is False
            r = await repo.get_recruiter(s, 50)
            assert r.active is False
        # /unban ничего не восстанавливает
        async with sessions() as s:
            await repo.set_banned(s, 50, False)
            await s.commit()
        async with sessions() as s:
            assert (await repo.get_vacancy(s, v1.id)).status == "closed"
            assert (await repo.get_candidate(s, 50)).active is False

    async def test_banned_recruiter_vacancy_out_of_feeds(self, env, sessions):
        """Забаненный рекрутер: его approved-вакансия не попадает ни в
        week_vacancies, ни в instant (B8)."""
        async with sessions() as s:
            await _mk_candidate(s, 60, frequency="instant")  # другой кандидат
            await _mk_recruiter(s, 50)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:b/3", title="Feed Python Dev"),
                author_user_id=50)
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
        # до бана вакансия подходит кандидату 60
        async with sessions() as s:
            cand = await repo.get_candidate(s, 60)
            _, total = await repo.week_vacancies(s, cand, limit=10)
            assert total == 1
        async with sessions() as s:
            await repo.set_banned(s, 50, True)
            await s.commit()
        async with sessions() as s:
            cand = await repo.get_candidate(s, 60)
            vacs, total = await repo.week_vacancies(s, cand, limit=10)
            assert (total, vacs) == (0, [])
        # instant-цикл ничего не доставляет: вакансия закрыта баном
        assert await instant_delivery_tick(_fast_ctx(env)) == 0
        assert tgmock.calls_of(env.main_bot, SendMessage) == []


# ---------------------------------------------------------------- B9

class TestSearchEscapingAndOffset:
    async def _mk_cands(self, sessions, n=5, about="Про опыт: Python и SQL"):
        async with sessions() as s:
            for i in range(n):
                uid = 700 + i
                await repo.upsert_user(s, uid, f"u{uid}")
                await repo.set_candidate(
                    s, uid, display_name=f"C{uid}", title="Python Dev",
                    about=about if i else "работаю со скидками 100% кэшбэк",
                    roles=["python"], levels=["senior"])
            await s.commit()

    async def test_percent_query_not_matching_all(self, sessions):
        await self._mk_cands(sessions)
        async with sessions() as s:
            found = await repo.search_candidates(s, ["100%"])
            assert [c.user_id for c in found] == [700]

    async def test_underscore_escaped(self, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 800, "u800")
            await repo.set_candidate(
                s, 800, display_name="C", title="Python Dev",
                about="люблю snake_case и Python", roles=["python"])
            await s.commit()
        async with sessions() as s:
            found = await repo.search_candidates(s, ["snake_case"])
            assert [c.user_id for c in found] == [800]
            found2 = await repo.search_candidates(s, ["snake"])
            assert [c.user_id for c in found2] == [800]

    async def test_offset_shifts_by_shown(self, env, sessions):
        """Дневной лимит обрезал страницу до 2 карточек — «дальше» ведёт на
        3-ю анкету, а не через целую страницу (B9)."""
        async with sessions() as s:
            await _mk_recruiter(s, 42, contact="@rec42")
            await s.commit()
        await self._mk_cands(sessions, n=5)
        # остаток дневного лимита — 2 карточки
        async with sessions() as s:
            await repo.bump_search_counter(s, 42,
                                           150 - 2)
            await s.commit()
        from app.handlers.recruiter import Search
        await set_state(env, 42, Search.query, {})
        await feed(env, upd(1, message=msg("python", 42)))
        cards = [c for c in tgmock.calls_of(env.main_bot, SendMessage)
                 if c.reply_markup and "Написать кандидату" in str(
                     [b.text for row in c.reply_markup.inline_keyboard
                      for b in row])]
        # показано ровно 2 (лимит), не 4 (страница)
        assert len(cards) == 2
        # кнопка «Ещё» ведёт на offset 2 — третья анкета
        nexts = [b.callback_data for kb in tgmock.sent_markups(env.main_bot)
                 for row in kb.inline_keyboard for b in row
                 if b.callback_data and b.callback_data.startswith("spg:")]
        assert "spg:2" in nexts
        # следующая страница начинается с 3-й анкеты
        async with sessions() as s:
            await repo.kv_set(s, repo.search_counter_key(42), "0")
            await s.commit()
        before = len(tgmock.calls_of(env.main_bot, SendMessage))
        await feed(env, upd(2, callback_query=cbq("spg:2", 42)))
        page2 = [c for c in tgmock.calls_of(env.main_bot, SendMessage)[before:]
                 if c.reply_markup and "Написать кандидату" in str(
                     [b.text for row in c.reply_markup.inline_keyboard
                      for b in row])]
        assert len(page2) == 3  # анкеты 3, 4, 5
        page1_texts = " ".join(c.text or "" for c in cards)
        for c in page2:
            assert (c.text or "") not in page1_texts


# ---------------------------------------------------------------- B10

class TestCardsNoTeaser:
    def test_each_paragraph_once_long(self):
        from app.models import Vacancy
        paras = [f"Абзац номер {i} с подробностями обязанностей." for i in
                 range(8)]
        v = Vacancy(source="channel:t", external_id="t/1", title="Dev",
                    description="\n\n".join(paras), contact_kind="username",
                    contact_value="hr", contact_display="@hr",
                    contact_url="https://t.me/hr", posted_at=utcnow())
        html = vacancy_card_html(v)
        for p in paras:
            assert html.count(p) == 1  # ровно один раз — без teaser-дубля
        assert "<blockquote expandable>" in html

    def test_short_description_plain(self):
        from app.models import Vacancy
        v = Vacancy(source="channel:t", external_id="t/2", title="Dev",
                    description="Короткое описание до трёхсот символов.",
                    contact_kind="username", contact_value="hr",
                    contact_display="@hr", contact_url="https://t.me/hr",
                    posted_at=utcnow())
        html = vacancy_card_html(v)
        assert "Короткое описание до трёхсот символов." in html
        assert "<blockquote expandable>" not in html


# ---------------------------------------------------------------- B11

class TestModRequireRoles:
    async def _seed_empty_roles(self, sessions):
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:rr/1",
                           title="Роли не распознаны вообще"))
            # forcibly без ролей
            v.roles = []
            await s.commit()
            return v.id

    async def test_approve_without_roles_blocked(self, env, sessions):
        vid = await self._seed_empty_roles(sessions)
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:ok", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "pending"  # не одобрена

    async def test_approve_after_roles_added(self, env, sessions):
        vid = await self._seed_empty_roles(sessions)
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        # проставляем роль через мультивыбор предложки
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:ok", ADMIN,
                                  message=msg("card", ADMIN))))
        await adp.feed_update(env.admin_bot, upd(
            2, callback_query=cbq(f"mr:{vid}:python:0", ADMIN,
                                  message=msg("roles", ADMIN))))
        await adp.feed_update(env.admin_bot, upd(
            3, callback_query=cbq(f"mrd:{vid}", ADMIN,
                                  message=msg("roles", ADMIN))))
        await adp.feed_update(env.admin_bot, upd(
            4, callback_query=cbq(f"mod:{vid}:ok", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"
            assert "python" in v.roles

    async def test_done_with_empty_roles_warns_again(self, env, sessions):
        """«Готово» без ролей — предупреждение повторяется (B11)."""
        vid = await self._seed_empty_roles(sessions)
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mro:{vid}", ADMIN,
                                  message=msg("card", ADMIN))))
        await adp.feed_update(env.admin_bot, upd(
            2, callback_query=cbq(f"mrd:{vid}", ADMIN,
                                  message=msg("roles", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "pending"
            assert v.roles == []

    async def test_mod_require_roles_false_allows(self, env, sessions):
        vid = await self._seed_empty_roles(sessions)
        env.ctx.cfg = replace(env.ctx.cfg, mod_require_roles=False)
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:ok", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"


class TestHirifyCrashConsistency:
    """v1.4: коммит на каждую карточку hirify — обрыв прохода не откатывает
    уже вставленные вакансии и надгробия SeenExternalId."""

    def _worker(self, cfg, fake):
        from worker.main import Worker

        w = Worker(cfg, channel_pause=0)
        w._ensure_hirify_logged_in = fake
        return w

    async def test_crash_midway_keeps_processed_cards(self, cfg, sessions,
                                                      monkeypatch):
        from worker.hirify import Card, ContactsResult, TGContact

        ok = Card(vacancy_id=101, slug="ok-one", source="telegram",
                  title="Разработчик поддержки", tldr="Опыт от года")
        noco = Card(vacancy_id=102, slug="no-co", source="telegram",
                    title="Менеджер поддержки", tldr="Опыт от года")
        boom = Card(vacancy_id=103, slug="boom", source="telegram",
                    title="Аналитик поддержки", tldr="Опыт от года")

        class Fake:
            async def fetch_catalog(self, params):
                return [ok, noco, boom]

            async def fetch_detail(self, slug):
                if slug == "boom":
                    raise RuntimeError("httpx умер посреди прохода")
                return {"clear_text": "Полный текст вакансии на русском " * 5}

            async def fetch_contacts(self, slug):
                if slug == "no-co":
                    return ContactsResult()
                return ContactsResult(contacts=(
                    TGContact("username", "hr_cc", "@hr_cc",
                              "https://t.me/hr_cc", "reveal"),))

        async def _client():
            return Fake()

        async def _no_sleep(sec):
            return None

        # v1.7 T2: проход больше не падает — паузы «человеческого темпа»
        # выполняются полностью; без мока тест спал бы 3 c на карточку
        monkeypatch.setattr("worker.main.asyncio.sleep", _no_sleep)
        w = self._worker(cfg, _client)
        async with sessions() as s:
            # v1.7 T2: RuntimeError от fetch_detail больше не роняет проход
            # (осознанная смена поведения): «упавшая» карточка копит счётчик
            # неудач и пропускается, обработанные до неё зафиксированы
            await w.hirify_pass(s)
            await s.commit()
        async with sessions() as s:
            # карточка 101: вакансия вставлена и зафиксирована
            v = await s.scalar(select(Vacancy).where(
                Vacancy.external_id == "hirify:101"))
            assert v is not None
            # карточка 102: надгробие «контактов нет» зафиксировано
            assert await s.get(SeenExternalId, "hirify:102") is not None
            # карточка 103: упала с неожидаемым исключением — ни вакансии,
            # ни надгробия (1 неудача < 3, будет повторена в след. проходе)
            assert await s.scalar(select(Vacancy).where(
                Vacancy.external_id == "hirify:103")) is None
            assert await s.get(SeenExternalId, "hirify:103") is None

    async def test_survivors_not_refetched_after_crash(self, cfg, sessions,
                                                       monkeypatch):
        """После обрыва следующий проход не дёргает детали зафиксированных
        карточек (надгробие и вакансия уже видны) — бюджет контактов
        не сжигается повторно."""
        from worker.hirify import Card, ContactsResult, TGContact

        card = Card(vacancy_id=201, slug="once", source="telegram",
                    title="Разработчик поддержки", tldr="Опыт от года")
        state = {"catalog_calls": 0, "detail_calls": 0, "died": False}

        class Fake:
            async def fetch_catalog(self, params):
                state["catalog_calls"] += 1
                return [card]

            async def fetch_detail(self, slug):
                state["detail_calls"] += 1
                if not state["died"]:
                    state["died"] = True
                    raise RuntimeError("первый проход умер на деталях")
                return {"clear_text": "Полный текст вакансии на русском " * 5}

            async def fetch_contacts(self, slug):
                return ContactsResult(contacts=(
                    TGContact("username", "hr_cc2", "@hr_cc2",
                              "https://t.me/hr_cc2", "reveal"),))

        async def _client():
            return Fake()

        async def _no_sleep(sec):
            return None

        monkeypatch.setattr("worker.main.asyncio.sleep", _no_sleep)
        w = self._worker(cfg, _client)
        async with sessions() as s:
            # v1.7 T2: падение деталей больше не роняет проход — карточка
            # просто не обработана (счётчик неудач 1, надгробия нет)
            await w.hirify_pass(s)
            await s.commit()
        async with sessions() as s:
            stats = await w.hirify_pass(s)
            await s.commit()
        assert stats[0] == 1  # второй проход довёл карточку до конца
        assert state["detail_calls"] == 2  # первый упал, второй повторил ЭТУ карточку
