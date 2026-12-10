"""v1.8 T6: статусы откликов и входящие для рекрутера.

VacancyApplication получает status (new|viewed|invited|declined) и
decided_at; уведомление рекрутеру о новом отклике — с кнопками
«Пригласить/Отказать»; в «Моих вакансиях» — кнопка «📨 Отклики (N)» со
списком откликнувшихся (показ карточки переводит new → viewed, скрытые
кандидаты не светятся); кандидат получает уведомление о решении.
"""
from datetime import timedelta

import pytest
from aiogram.methods import (
    AnswerCallbackQuery, EditMessageText, SendMessage,
)
from sqlalchemy import inspect, text

from app import repo, texts
from app.models import Base, VacancyApplication, utcnow
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_fanout import forbid_for
from tests.test_repo import make_pv

REC = 500      # рекрутер-автор
REC2 = 501     # чужой рекрутер
CAND = 42      # кандидат


async def _mk_recruiter_vacancy(sessions, *, uid=REC, title="Senior Python"):
    async with sessions() as s:
        await repo.upsert_user(s, uid, f"u{uid}")
        await repo.set_verified(s, uid)
        await repo.set_recruiter(s, uid, display_name="HR", company="Acme",
                                 contact="@hr_acme")
        v = await repo.insert_parsed_vacancy(
            s, make_pv(title=title), ttl_days=21, author_user_id=uid)
        await repo.decide_vacancy(s, v.id, True, 1)
        await s.commit()
        return v.id


async def _mk_candidate(sessions, uid=CAND, *, searchable=True):
    async with sessions() as s:
        await repo.upsert_user(s, uid, f"u{uid}")
        await repo.set_candidate(
            s, uid, display_name="Анна", title="Python Dev", about="x" * 60,
            roles=["python"], levels=["senior"], searchable=searchable)
        await s.commit()


async def _apply(sessions, uid=CAND, vid: int = 0, *, delay_hours=0):
    """Отклик напрямую в БД (для тестов списков и статусов)."""
    async with sessions() as s:
        await repo.add_application(s, uid, vid)
        if delay_hours:
            app = await s.get(VacancyApplication, (uid, vid))
            app.created_at = utcnow() - timedelta(hours=delay_hours)
        await s.commit()


def _alert_texts(env) -> list[str]:
    return [c.text or "" for c in env.main_bot.session.calls
            if isinstance(c, AnswerCallbackQuery)]


def _sent_texts_to(bot, chat_id: int) -> list[str]:
    return [c.text or "" for c in tgmock.calls_of(bot, SendMessage)
            if c.chat_id == chat_id]


def _kb_datas_of_last(bot, chat_id: int) -> list[str]:
    """callback_data кнопок последнего SendMessage в chat_id."""
    datas: list[str] = []
    for c in tgmock.calls_of(bot, SendMessage):
        if c.chat_id != chat_id or not c.reply_markup:
            continue
        datas = [b.callback_data for row in c.reply_markup.inline_keyboard
                 for b in row if b.callback_data]
    return datas


# ---------------------------------------------------------------- репозиторий

class TestSetApplicationStatus:
    async def test_transitions_and_idempotency(self, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        async with sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "new" and app.decided_at is None
            # new → viewed (показ карточки)
            assert await repo.set_application_status(s, vid, CAND, "viewed")
            # viewed → invited — решение, decided_at заполняется
            assert await repo.set_application_status(s, vid, CAND, "invited")
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "invited" and app.decided_at is not None
            # повторное решение отклоняется, статус не меняется
            assert not await repo.set_application_status(s, vid, CAND, "declined")
            assert not await repo.set_application_status(s, vid, CAND, "viewed")
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "invited"
            await s.commit()

    async def test_declined_is_terminal_and_back_transition(self, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        async with sessions() as s:
            assert await repo.set_application_status(s, vid, CAND, "declined")
            assert not await repo.set_application_status(s, vid, CAND, "invited")
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "declined" and app.decided_at is not None

    async def test_invalid_target_and_missing(self, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        async with sessions() as s:
            # целевой статус вне допустимых
            assert not await repo.set_application_status(s, vid, CAND, "new")
            assert not await repo.set_application_status(s, vid, CAND, "мусор")
            # отклика нет
            assert not await repo.set_application_status(s, vid, 999, "invited")


class TestVacancyApplicationsList:
    async def test_order_and_statuses(self, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        for uid, hours in ((60, 5), (61, 3), (62, 1)):
            await _mk_candidate(sessions, uid)
            await _apply(sessions, uid, vid, delay_hours=hours)
        async with sessions() as s:
            await repo.set_application_status(s, vid, 61, "invited")
            await s.commit()
        async with sessions() as s:
            cands, statuses, total = await repo.vacancy_applications(
                s, vid, limit=10, offset=0)
        # свежие отклики сверху (created_at DESC)
        assert [c.user_id for c in cands] == [62, 61, 60]
        assert total == 3
        assert statuses == {60: "new", 61: "invited", 62: "new"}

    async def test_pagination(self, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        for i in range(5):
            await _mk_candidate(sessions, 70 + i)
            await _apply(sessions, 70 + i, vid)
        async with sessions() as s:
            page, _, total = await repo.vacancy_applications(
                s, vid, limit=4, offset=0)
            assert len(page) == 4 and total == 5
            page2, _, _ = await repo.vacancy_applications(
                s, vid, limit=4, offset=4)
            assert len(page2) == 1
            # страницы не пересекаются
            assert {c.user_id for c in page}.isdisjoint(
                {c.user_id for c in page2})

    async def test_hidden_candidate_excluded(self, sessions):
        """Скрывшийся от рекрутеров кандидат не попадает в список (тот же
        предикат видимости, что в visible_candidates)."""
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions, 80, searchable=True)
        await _mk_candidate(sessions, 81, searchable=False)
        await _apply(sessions, 80, vid)
        await _apply(sessions, 81, vid)
        async with sessions() as s:
            cands, statuses, total = await repo.vacancy_applications(
                s, vid, limit=10, offset=0)
        assert [c.user_id for c in cands] == [80]
        assert total == 1

    async def test_blocked_and_inactive_excluded(self, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions, 82)   # видимый
        await _mk_candidate(sessions, 83)   # станет blocked
        await _mk_candidate(sessions, 84)   # деактивирует анкету
        for uid in (82, 83, 84):
            await _apply(sessions, uid, vid)
        async with sessions() as s:
            u = await repo.get_user(s, 83)
            u.blocked = True
            c = await repo.get_candidate(s, 84)
            c.active = False
            await s.commit()
            cands, _, total = await repo.vacancy_applications(
                s, vid, limit=10, offset=0)
        assert [c.user_id for c in cands] == [82]
        assert total == 1


# ---------------------------------------------------------------- хендлеры

class TestApplyNotifyButtons:
    async def test_notify_has_decision_buttons(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        await feed(env, upd(2, callback_query=cbq(f"apply_ok:{vid}", CAND)))
        to_rec = [c for c in tgmock.calls_of(env.ctx.bot, SendMessage)
                  if c.chat_id == REC and "Новый отклик" in (c.text or "")]
        assert to_rec, "уведомление рекрутеру должно прийти"
        kb = to_rec[-1].reply_markup
        datas = [b.callback_data for row in kb.inline_keyboard
                 for b in row if b.callback_data]
        assert f"appl:inv:{vid}:{CAND}" in datas
        assert f"appl:dec:{vid}:{CAND}" in datas
        # callback_data в лимите Telegram
        assert all(len(d.encode()) <= 64 for d in datas)


class TestDecisionCallback:
    async def test_invite_flow(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        await feed(env, upd(1, callback_query=cbq(
            f"appl:inv:{vid}:{CAND}", REC)))
        async with env.sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "invited" and app.decided_at is not None
        # сообщение дополнено вердиктом, кнопки сняты
        edits = tgmock.calls_of(env.ctx.bot, EditMessageText)
        assert any("Приглашён" in (c.text or "") and c.reply_markup is None
                   for c in edits)
        # кандидат получил уведомление
        assert any("заинтересовался" in t for t in _sent_texts_to(env.ctx.bot, CAND))

    async def test_decline_flow(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        await feed(env, upd(1, callback_query=cbq(
            f"appl:dec:{vid}:{CAND}", REC)))
        async with env.sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "declined"
        assert any("выбрал других кандидатов" in t
                   for t in _sent_texts_to(env.ctx.bot, CAND))

    async def test_repeated_decision_alert(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        await feed(env, upd(1, callback_query=cbq(
            f"appl:inv:{vid}:{CAND}", REC)))
        await feed(env, upd(2, callback_query=cbq(
            f"appl:dec:{vid}:{CAND}", REC)))
        assert any("Решение уже принято" in t for t in _alert_texts(env))
        async with env.sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "invited"   # первое решение в силе

    async def test_foreign_recruiter_no_access(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        async with sessions() as s:
            await repo.upsert_user(s, REC2, f"u{REC2}")
            await repo.set_verified(s, REC2)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq(
            f"appl:inv:{vid}:{CAND}", REC2)))
        assert any("Нет доступа" in t for t in _alert_texts(env))
        async with env.sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "new"

    async def test_admin_can_decide_any(self, env, sessions):
        from tests.test_block1 import ADMIN

        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        await feed(env, upd(1, callback_query=cbq(
            f"appl:inv:{vid}:{CAND}", ADMIN)))
        async with env.sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "invited"

    async def test_forbidden_candidate_does_not_crash(self, env, sessions):
        """Кандидат заблокировал бота: решение сохраняется, кандидат
        помечается blocked, обработчик не падает."""
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        env.ctx.bot.session.results[SendMessage] = forbid_for(CAND)
        await feed(env, upd(1, callback_query=cbq(
            f"appl:inv:{vid}:{CAND}", REC)))
        async with env.sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "invited"
            u = await repo.get_user(s, CAND)
            assert u.blocked is True

    async def test_garbage_callback_ignored(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        await feed(env, upd(1, callback_query=cbq(
            f"appl:inv:{vid}:notanumber", REC)))
        await feed(env, upd(2, callback_query=cbq("appl:zzz:1:2", REC)))
        async with env.sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "new"


class TestMyVacanciesApplications:
    async def test_apps_button_in_my_vacancies(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        await feed(env, upd(1, message=msg("/myvacancies", REC)))
        datas = _kb_datas_of_last(env.ctx.bot, REC)
        assert f"myvac:apps:{vid}:0" in datas

    async def test_apps_list_marks_viewed(self, env, sessions):
        """Список откликов: карточка + статус; показ переводит new → viewed;
        под карточкой кнопки решений."""
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        await feed(env, upd(1, callback_query=cbq(f"myvac:apps:{vid}:0", REC)))
        async with env.sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "viewed" and app.decided_at is None
        texts_rec = _sent_texts_to(env.ctx.bot, REC)
        assert any("Отклики на" in t for t in texts_rec)
        assert any(texts.APP_STATUS_TITLES["viewed"] in t
                   for t in texts_rec)
        assert f"appl:inv:{vid}:{CAND}" in _kb_datas_of_last(env.ctx.bot, REC)

    async def test_apps_list_pagination(self, env, sessions):
        """Пять откликов при SEARCH_PAGE_SIZE=4: первая страница — 4 карточки
        и «Ещё ›», вторая — последняя; скрытые кандидаты не считаются."""
        vid = await _mk_recruiter_vacancy(sessions)
        for i in range(5):
            await _mk_candidate(sessions, 90 + i)
            await _apply(sessions, 90 + i, vid)
        await feed(env, upd(1, callback_query=cbq(f"myvac:apps:{vid}:0", REC)))
        assert f"myvac:apps:{vid}:4" in _kb_datas_of_last(env.ctx.bot, REC)
        # страница 2
        await feed(env, upd(2, callback_query=cbq(f"myvac:apps:{vid}:4", REC)))
        async with env.sessions() as s:
            for i in range(5):
                app = await s.get(VacancyApplication, (90 + i, vid))
                assert app.status == "viewed"

    async def test_apps_foreign_recruiter_no_access(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        async with sessions() as s:
            await repo.upsert_user(s, REC2, f"u{REC2}")
            await repo.set_verified(s, REC2)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq(f"myvac:apps:{vid}:0", REC2)))
        assert any(texts.APP_NO_ACCESS in t
                   for t in _sent_texts_to(env.ctx.bot, REC2))


# ---------------------------------------------------------------- миграция

class TestApplicationsMigration:
    async def test_init_db_adds_status_columns(self, tmp_path):
        """Старая схема без status/decided_at: init_db добавляет обе колонки,
        существующим строкам проставляется DEFAULT 'new'."""
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

        from app.db import init_db

        url = f"sqlite+aiosqlite:///{tmp_path}/apps.db"
        engine = create_async_engine(url)
        # «старая» схема: всё, кроме vacancy_applications; сама таблица —
        # вручную, без новых колонок
        async with engine.begin() as conn:
            tables = [t for name, t in Base.metadata.tables.items()
                      if name != "vacancy_applications"]
            await conn.run_sync(Base.metadata.create_all, tables=tables)
            await conn.execute(text(
                "CREATE TABLE vacancy_applications ("
                "user_id INTEGER NOT NULL, vacancy_id INTEGER NOT NULL, "
                "created_at TIMESTAMP, "
                "PRIMARY KEY (user_id, vacancy_id), "
                "FOREIGN KEY(user_id) REFERENCES users (id), "
                "FOREIGN KEY(vacancy_id) REFERENCES vacancies (id))"))
            await conn.execute(text(
                "INSERT INTO vacancy_applications (user_id, vacancy_id, "
                "created_at) VALUES (1, 1, '2024-01-01 00:00:00')"))
        await init_db(engine)
        async with engine.begin() as conn:
            cols = {c["name"]: c for c in
                    (await conn.run_sync(
                        lambda sync_conn: inspect(sync_conn)
                        .get_columns("vacancy_applications")))}
        assert "status" in cols and "decided_at" in cols
        async with AsyncSession(engine) as s:
            app = await s.get(VacancyApplication, (1, 1))
            assert app.status == "new" and app.decided_at is None
        await engine.dispose()

    async def test_new_rows_get_new_status(self, sessions):
        """Свежая схема: add_application пишет status='new' по умолчанию."""
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await _apply(sessions, CAND, vid)
        async with sessions() as s:
            app = await s.get(VacancyApplication, (CAND, vid))
            assert app.status == "new"


@pytest.mark.parametrize("data,ok", [
    ("appl:inv:1:2", True),
    ("appl:dec:1:2", True),
    ("appl:inv:1", False),
    ("appl:inv:a:b", False),
    ("appl:zzz:1:2", False),
])
def test_callback_data_format(data, ok):
    """Формат appl:<inv|dec>:<vid>:<uid> — только два варианта решения,
    vid и uid — числа."""
    parts = data.split(":")
    valid = (len(parts) == 4 and parts[1] in ("inv", "dec")
             and parts[2].isdigit() and parts[3].isdigit())
    assert valid == ok
