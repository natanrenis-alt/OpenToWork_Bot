"""Блок B: надёжность, безопасность, данные — миграции, приватность, ошибки."""
from aiogram.methods import (
    AnswerCallbackQuery, SendDocument, SendVideo,
)
from aiogram.types import BufferedInputFile, ErrorEvent, Update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

from app import repo, texts
from app.db import _MIGRATION_INDEXES, init_db, make_engine
from app.distribution import ensure_blobs
from app.keyboards import role_choice_kb
from app.models import VacancyLike
from app.runner import errors_handler
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

ADMIN = 8111750343


# ---------------------------------------------------------------- B1


class TestDbHardening:
    def test_migration_indexes_use_if_not_exists(self):
        """D2: индексы идут через CREATE INDEX IF NOT EXISTS (оба диалекта)."""
        for stmt in _MIGRATION_INDEXES:
            assert "IF NOT EXISTS" in stmt

    async def test_migrations_restore_dropped_column_and_indexes(self, tmp_path):
        """«Старая» база без fingerprint и новых индексов → init_db добавляет."""
        eng = make_engine(f"sqlite+aiosqlite:///{tmp_path}/old.db")
        await init_db(eng)
        async with eng.begin() as conn:
            await conn.execute(text("DROP INDEX ix_vacancies_fingerprint"))
            await conn.execute(text("DROP INDEX ix_vacancies_status_approved"))
            await conn.execute(text("DROP INDEX ix_vacancy_reports_vac"))
            await conn.execute(text("ALTER TABLE vacancies DROP COLUMN fingerprint"))
        await init_db(eng)  # миграции должны вернуть недостающее
        async with eng.begin() as conn:
            idx = {r[0] for r in await conn.execute(
                text("SELECT name FROM sqlite_master WHERE type='index'"))}
            cols = {r[1] for r in await conn.execute(
                text("PRAGMA table_info(vacancies)"))}
        assert "fingerprint" in cols
        assert {"ix_vacancies_status_approved", "ix_vacancies_fingerprint",
                "ix_vacancy_reports_vac"} <= idx
        await eng.dispose()

    async def test_indexes_exist_on_fresh_db(self, engine):
        """T6: диалект-независимая проверка через Inspector — sqlite_master
        только на SQLite, на PostgreSQL каталог другой."""
        async with engine.connect() as conn:
            idx = await conn.run_sync(lambda c: {
                i["name"]
                for t in ("vacancies", "vacancy_reports")
                for i in sa_inspect(c).get_indexes(t)
            })
        assert {"ix_vacancies_status_approved", "ix_vacancies_fingerprint",
                "ix_vacancy_reports_vac"} <= idx

    async def test_fingerprint_filled_and_stable(self, session):
        """A1: отпечаток — sha256[:32] от нормализованного содержимого."""
        from app.parsing import content_fingerprint
        v1 = await repo.insert_parsed_vacancy(
            session, make_pv(external_id="tg:b1/1"))
        assert v1.fingerprint
        assert v1.fingerprint == content_fingerprint(
            v1.title, v1.company, v1.description)
        # одинаковое содержимое с разным форматированием → один отпечаток
        assert content_fingerprint(
            "Senior  PYTHON  Разработчик", "Acme  Corp.",
            "Опыт от 3 лет.\nУдалённо!") == content_fingerprint(
            "senior python разработчик", "acme corp.",
            "опыт от 3 лет. удалённо")

    async def test_search_does_not_load_deferred_blobs(self, session):
        await repo.upsert_user(session, 1, "a")
        await repo.set_candidate(session, 1, display_name="A", title="Python Dev",
                                 about="опыт", roles=["python"], levels=["middle"],
                                 cv_blob=b"X" * 4096, photo_blob=b"JPG")
        found = await repo.search_candidates(session, ["python"])
        assert [c.user_id for c in found] == [1]
        assert "cv_blob" not in found[0].__dict__   # CV не поехал из БД
        assert "photo_blob" not in found[0].__dict__

    async def test_only_photo_filter_is_sql_side(self, session):
        await repo.upsert_user(session, 1, "a")
        await repo.set_candidate(session, 1, display_name="A", title="Python Dev",
                                 about="опыт", roles=["python"], levels=["middle"],
                                 photo_blob=b"JPG")
        await repo.upsert_user(session, 2, "b")
        await repo.set_candidate(session, 2, display_name="B", title="Python Dev",
                                 about="опыт", roles=["python"], levels=["middle"])
        found = await repo.search_candidates(session, ["python"], only_photo=True)
        assert [c.user_id for c in found] == [1]
        assert "photo_blob" not in found[0].__dict__  # фильтр по SQL, не по blob

    async def test_ensure_blobs_loads_deferred(self, session):
        await repo.upsert_user(session, 1, "a")
        await repo.set_candidate(session, 1, display_name="A", title="T", about="x",
                                 cv_blob=b"PDFDATA")
        c = await repo.get_candidate(session, 1)
        assert "cv_blob" not in c.__dict__
        await ensure_blobs(session, c, "cv_blob")
        assert c.cv_blob == b"PDFDATA"


# ---------------------------------------------------------------- B2


async def seed_pair(sessions, *, active=True):
    """Кандидат 42 (анкета) и рекрутер 100; оба верифицированы."""
    async with sessions() as s:
        for uid in (42, 100):
            await repo.upsert_user(s, uid, f"u{uid}")
            await repo.set_verified(s, uid)
        await repo.set_candidate(s, 42, display_name="Анна", title="Python Dev",
                                 about="опыт", roles=["python"], levels=["middle"],
                                 cv_blob=b"PDF", contact="@anna", active=active)
        await repo.set_recruiter(s, 100, display_name="Натан", contact="@natan",
                                 company="ACME")
        await s.commit()


class TestRecruiterOnlyCallbacks:
    async def test_cv_denied_without_recruiter_profile(self, env):
        await seed_pair(env.sessions)
        await feed(env, upd(1, callback_query=cbq("cv:42", 42)))  # кандидат, не рекрутер
        alerts = [c.text for c in tgmock.calls_of(env.main_bot, AnswerCallbackQuery)]
        assert texts.RECRUITERS_ONLY in alerts
        assert tgmock.calls_of(env.main_bot, SendDocument) == []

    async def test_recruiter_gets_cv(self, env):
        await seed_pair(env.sessions)
        await feed(env, upd(1, callback_query=cbq("cv:42", 100)))
        docs = tgmock.calls_of(env.main_bot, SendDocument)
        # CV уехал из БД (deferred-блоб подгружен и отправлен файлом)
        assert docs and isinstance(docs[0].document, BufferedInputFile)
        assert docs[0].document.data == b"PDF"

    async def test_admin_bypasses_recruiter_guard(self, env):
        await seed_pair(env.sessions)
        await feed(env, upd(1, callback_query=cbq("liker:42", ADMIN)))
        async with env.sessions() as s:
            likes = await repo.my_favorites(s, ADMIN)
        assert [c.user_id for c in likes] == [42]

    async def test_inactive_candidate_unavailable(self, env):
        await seed_pair(env.sessions, active=False)
        await feed(env, upd(1, callback_query=cbq("cv:42", 100)))
        alerts = [c.text for c in tgmock.calls_of(env.main_bot, AnswerCallbackQuery)]
        assert texts.CARD_UNAVAILABLE in alerts
        assert tgmock.calls_of(env.main_bot, SendDocument) == []

    async def test_liker_without_recruiter_denied(self, env):
        await seed_pair(env.sessions)
        await feed(env, upd(1, callback_query=cbq("liker:42", 42)))
        alerts = [c.text for c in tgmock.calls_of(env.main_bot, AnswerCallbackQuery)]
        assert texts.RECRUITERS_ONLY in alerts

    async def test_vid_denied_without_recruiter(self, env):
        await seed_pair(env.sessions)
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            cand.video_file_id = "vid42"
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("vid:42", 42)))
        assert tgmock.calls_of(env.main_bot, SendVideo) == []


async def seed_vacancy(sessions, status: str) -> int:
    async with sessions() as s:
        v = await repo.insert_parsed_vacancy(s, make_pv(external_id=f"tg:b2/{status}"))
        if status == "approved":
            await repo.decide_vacancy(s, v.id, True, 1)
        await s.commit()
        return v.id


class TestVacancyStatusCallbacks:
    async def test_like_pending_vacancy_denied(self, env):
        vid = await seed_vacancy(env.sessions, "pending")
        await feed(env, upd(1, callback_query=cbq(f"like:v:{vid}", 42)))
        alerts = [c.text for c in tgmock.calls_of(env.main_bot, AnswerCallbackQuery)]
        assert texts.VACANCY_UNAVAILABLE in alerts
        async with env.sessions() as s:
            assert await s.get(VacancyLike, (42, vid)) is None  # лайк не записан

    async def test_like_approved_vacancy_works(self, env):
        vid = await seed_vacancy(env.sessions, "approved")
        await feed(env, upd(1, callback_query=cbq(f"like:v:{vid}", 42)))
        async with env.sessions() as s:
            from app.distribution import vacancy_like_state
            likes, liked = await vacancy_like_state(s, vid, 42)
        assert liked is True and likes == 1

    async def test_report_pending_vacancy_denied(self, env):
        vid = await seed_vacancy(env.sessions, "pending")
        await feed(env, upd(1, callback_query=cbq(f"report:v:{vid}", 42)))
        async with env.sessions() as s:
            assert await repo.open_vacancy_reports(s) == []

    async def test_repv_pending_vacancy_no_report(self, env):
        vid = await seed_vacancy(env.sessions, "pending")
        await feed(env, upd(1, callback_query=cbq(f"repv:{vid}:spam", 42)))
        async with env.sessions() as s:
            assert await repo.open_vacancy_reports(s) == []

    async def test_repv_approved_vacancy_records_report(self, env):
        vid = await seed_vacancy(env.sessions, "approved")
        await feed(env, upd(1, callback_query=cbq(f"repv:{vid}:spam", 42)))
        async with env.sessions() as s:
            rows = await repo.open_vacancy_reports(s)
        assert rows and rows[0][1].id == vid


class TestRoleChoiceFallback:
    async def test_vacancies_without_profile_shows_role_kb(self, env):
        await feed(env, upd(1, message=msg("/vacancies", 42)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert texts.ROLE_CHOICE in joined
        markups = tgmock.sent_markups(env.main_bot)
        assert any([b.callback_data for row in kb.inline_keyboard for b in row]
                   == [b.callback_data for row in role_choice_kb().inline_keyboard
                       for b in row] for kb in markups)

    async def test_vac_page_without_profile_shows_role_kb(self, env):
        await feed(env, upd(1, callback_query=cbq("vac:0", 42)))
        markups = tgmock.sent_markups(env.main_bot)
        assert markups  # ROLE_CHOICE пришёл с клавиатурой


# ---------------------------------------------------------------- B3


class TestGlobalErrorHandler:
    async def test_callback_error_answers_hint(self, env):
        # v1.7 T5: vac:abc больше не падает (невалидные числа — тихий
        # cb.answer), поэтому глобальный хвост проверяем на колбэке,
        # который действительно кидает исключение (int("abc") в like)
        await feed(env, upd(1, callback_query=cbq("like:v:abc", 42)))
        alerts = [c.text for c in tgmock.calls_of(env.main_bot, AnswerCallbackQuery)]
        assert texts.ERROR_HINT in alerts

    async def test_message_error_answers_hint(self, env, monkeypatch):
        async def boom(*a, **kw):
            raise RuntimeError("db hiccup")
        monkeypatch.setattr(repo, "get_candidate", boom)
        await feed(env, upd(1, message=msg("/vacancies", 42)))
        assert texts.ERROR_HINT in tgmock.sent_texts(env.main_bot)

    async def test_not_modified_ignored_silently(self, caplog, env):
        import logging

        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import EditMessageText
        exc = TelegramBadRequest(
            method=EditMessageText(chat_id=1, message_id=1, text="x"),
            message="Bad Request: message is not modified")
        with caplog.at_level(logging.ERROR):
            result = await errors_handler(
                ErrorEvent(update=Update(update_id=1), exception=exc),
                env.ctx)
        assert result is True
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]

    async def test_other_errors_logged(self, caplog, env):
        import logging
        from app import obs

        obs.reset_throttle()
        with caplog.at_level(logging.ERROR):
            await errors_handler(
                ErrorEvent(update=Update(update_id=1),
                           exception=RuntimeError("boom")),
                env.ctx)
        assert any("Необработанная ошибка" in r.getMessage()
                   for r in caplog.records)
