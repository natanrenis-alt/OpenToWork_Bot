"""Блок D (v1.4): отклики кандидатов на вакансии рекрутеров.

Кнопка «📨 Откликнуться» — только у вакансий с author_user_id; семь
проверок перед откликом; подтверждение; доставка рекрутеру уведомления +
карточки; CV/видео открывшегося отклика бесплатны; счётчик в «Моих
вакансиях»; TTL-уборка снимает отклики до удаления вакансий (FK на PG).
"""
from datetime import timedelta

from aiogram.methods import (
    AnswerCallbackQuery, DeleteMessage, EditMessageReplyMarkup, SendMessage,
)
from sqlalchemy import select

from app import repo, texts
from app.distribution import send_vacancy_card
from app.models import VacancyApplication, utcnow
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_fanout import forbid_for
from tests.test_repo import make_pv

REC = 500   # рекрутер-автор
CAND = 42   # кандидат


async def _mk_recruiter_vacancy(sessions, *, uid=REC, approved=True,
                                title="Senior Python Developer"):
    """Активный (и верифицированный — иначе гейт перехватит) рекрутер +
    его вакансия (по умолчанию одобренная)."""
    async with sessions() as s:
        await repo.upsert_user(s, uid, f"u{uid}")
        await repo.set_verified(s, uid)
        await repo.set_recruiter(s, uid, display_name="HR", company="Acme",
                                 contact="@hr_acme")
        v = await repo.insert_parsed_vacancy(
            s, make_pv(title=title), ttl_days=21, author_user_id=uid)
        if approved:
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


def _card_datas(bot, method=SendMessage):
    """callback_data всех кнопок последней клавиатуры (отправка или эдит)."""
    out = []
    for c in tgmock.calls_of(bot, method):
        kb = c.reply_markup
        if kb:
            out.append([b.callback_data for row in kb.inline_keyboard
                        for b in row if b.callback_data])
    return out[-1] if out else []


def _alert_texts(env) -> list[str]:
    return [c.text or "" for c in env.main_bot.session.calls
            if isinstance(c, AnswerCallbackQuery)]


# ---------------------------------------------------------------- кнопка на карточке

class TestApplyButton:
    async def test_button_on_recruiter_vacancy_only(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        async with sessions() as s:
            channel_v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:ch/1", title="Channel Python Job"))
            await repo.decide_vacancy(s, channel_v.id, True, 1)
            await s.commit()
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            await send_vacancy_card(env.ctx.bot, s, CAND, v, CAND)
        assert f"apply:{vid}" in _card_datas(env.main_bot)
        async with sessions() as s:
            ch_v = await repo.get_vacancy(s, channel_v.id)
            await send_vacancy_card(env.ctx.bot, s, CAND, ch_v, CAND)
        assert f"apply:{channel_v.id}" not in _card_datas(env.main_bot)

    async def test_button_survives_like(self, env, sessions):
        """После лайка кнопка «Откликнуться» не пропадает (D3)."""
        vid = await _mk_recruiter_vacancy(sessions)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            await send_vacancy_card(env.ctx.bot, s, CAND, v, CAND)
        await feed(env, upd(1, callback_query=cbq(f"like:v:{vid}", CAND)))
        edits = _card_datas(env.main_bot, EditMessageReplyMarkup)
        assert f"apply:{vid}" in edits
        assert f"like:v:{vid}" in edits

    async def test_button_survives_report(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            await send_vacancy_card(env.ctx.bot, s, CAND, v, CAND)
        await feed(env, upd(1, callback_query=cbq(f"report:v:{vid}", CAND)))
        await feed(env, upd(2, callback_query=cbq(f"repv:{vid}:spam", CAND)))
        edits = _card_datas(env.main_bot, EditMessageReplyMarkup)
        assert f"apply:{vid}" in edits


# ---------------------------------------------------------------- семь проверок

class TestApplyChecks:
    async def test_check1_missing_or_not_available(self, env, sessions):
        # несуществующая вакансия
        await feed(env, upd(1, callback_query=cbq("apply:999999", CAND)))
        assert texts.VACANCY_UNAVAILABLE in _alert_texts(env)
        # канальная (без автора) — тоже
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:ch/2", title="Channel Job 2"))
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
        await feed(env, upd(2, callback_query=cbq(f"apply:{v.id}", CAND)))
        assert _alert_texts(env).count(texts.VACANCY_UNAVAILABLE) == 2

    async def test_check1_pending_vacancy(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions, approved=False)
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        assert texts.VACANCY_UNAVAILABLE in _alert_texts(env)

    async def test_check2_own_vacancy(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions, uid=CAND)
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("Это ваша вакансия" in t for t in _alert_texts(env))

    async def test_check3_no_candidate_profile(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("Сначала заполните профиль" in t for t in _alert_texts(env))

    async def test_check4_hidden_candidate(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions, searchable=False)
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("анкета скрыта от рекрутеров" in t for t in _alert_texts(env))

    async def test_check5_recruiter_unavailable_variants(self, env, sessions):
        # (а) профиль рекрутера деактивирован
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        async with env.sessions() as s:
            await repo.set_recruiter_active(s, REC, False)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("недоступен" in t for t in _alert_texts(env))
        # (б) автор забанен (флаг напрямую: set_banned ещё закрывает вакансии,
        # и тогда сработала бы проверка 1, а не 5)
        async with env.sessions() as s:
            await repo.set_recruiter_active(s, REC, True)
            author = await repo.get_user(s, REC)
            author.banned = True
            await s.commit()
        env.main_bot.session.calls.clear()
        await feed(env, upd(2, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("недоступен" in t for t in _alert_texts(env))
        # (в) автор blocked
        async with env.sessions() as s:
            author = await repo.get_user(s, REC)
            author.banned = False
            await repo.mark_blocked(s, REC, True)
            await s.commit()
        env.main_bot.session.calls.clear()
        await feed(env, upd(3, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("недоступен" in t for t in _alert_texts(env))

    async def test_check6_already_applied(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        async with sessions() as s:
            await repo.add_application(s, CAND, vid)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("уже откликались" in t for t in _alert_texts(env))

    async def test_check7_daily_limit(self, env, sessions, cfg):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        # лимит 1: сегодняшний отклик на другую вакансию уже есть
        async with sessions() as s:
            other = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:lim/1", title="Other Python Job"),
                author_user_id=REC)
            await repo.decide_vacancy(s, other.id, True, 1)
            await repo.add_application(s, CAND, other.id)
            await s.commit()
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "apply_max_per_day": 1})
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("Лимит откликов" in t for t in _alert_texts(env))

    async def test_admin_bypasses_limit(self, env, sessions, cfg):
        vid = await _mk_recruiter_vacancy(sessions)
        # админ (8111750343) откликается при исчерпанном лимите
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "apply_max_per_day": 1})
        async with sessions() as s:
            await repo.upsert_user(s, 8111750343, "admin")
            await repo.set_candidate(
                s, 8111750343, display_name="A", title="T", about="x" * 60,
                roles=["python"], levels=["senior"])
            other = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:adm/1", title="Admin Target Job"),
                author_user_id=REC)
            await repo.decide_vacancy(s, other.id, True, 1)
            await repo.add_application(s, 8111750343, other.id)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq(
            f"apply:{vid}", 8111750343)))
        assert any("Отправить вашу анкету" in t
                   for t in tgmock.sent_texts(env.main_bot))


# ---------------------------------------------------------------- успешный отклик

class TestApplySuccess:
    async def test_full_flow(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        # подтверждение
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any("Отправить вашу анкету" in t for t in sent)
        assert any("Senior Python Developer" in t for t in sent)
        datas = _card_datas(env.main_bot)
        assert f"apply_ok:{vid}" in datas and "apply_no" in datas
        # отправка
        await feed(env, upd(2, callback_query=cbq(f"apply_ok:{vid}", CAND)))
        to_rec = [c for c in tgmock.calls_of(env.ctx.bot, SendMessage)
                  if c.chat_id == REC]
        assert any("Новый отклик" in (c.text or "") for c in to_rec)
        # карточка кандидата дошла рекрутеру (текст карточки отдельным сообщением)
        assert len(to_rec) >= 2
        async with env.sessions() as s:
            assert await repo.has_applied(s, CAND, vid) is True
        # повторный отклик отклонён
        await feed(env, upd(3, callback_query=cbq(f"apply:{vid}", CAND)))
        assert any("уже откликались" in t for t in _alert_texts(env))

    async def test_cancel_deletes_confirmation(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        await feed(env, upd(2, callback_query=cbq("apply_no", CAND)))
        deletes = tgmock.calls_of(env.main_bot, DeleteMessage)
        assert deletes, "сообщение подтверждения должно удалиться"
        async with env.sessions() as s:
            assert await repo.has_applied(s, CAND, vid) is False

    async def test_forbidden_recruiter_no_application(self, env, sessions):
        """Forbidden у рекрутера: автор помечен blocked, отклик НЕ записан,
        кандидат получил «недоступен»."""
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        # чат рекрутера «закрыт»: Forbidden на отправку рекрутеру
        env.ctx.bot.session.results[SendMessage] = forbid_for(REC)
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        await feed(env, upd(2, callback_query=cbq(f"apply_ok:{vid}", CAND)))
        assert any("недоступен" in t for t in _alert_texts(env))
        async with env.sessions() as s:
            assert await repo.has_applied(s, CAND, vid) is False
            author = await repo.get_user(s, REC)
            assert author.blocked is True

    async def test_apply_makes_cv_free(self, env, sessions):
        """Отклик даёт бесплатный CV: бюджет очков рекрутера не списывается."""
        vid = await _mk_recruiter_vacancy(sessions)
        await _mk_candidate(sessions)
        async with sessions() as s:  # у кандидата есть CV (по file_id)
            cand = await repo.get_candidate(s, CAND)
            cand.cv_file_id = "cv-file-42"
            await s.commit()
        await feed(env, upd(1, callback_query=cbq(f"apply:{vid}", CAND)))
        await feed(env, upd(2, callback_query=cbq(f"apply_ok:{vid}", CAND)))
        # рекрутер жмёт CV в присланной карточке
        await feed(env, upd(3, callback_query=cbq(f"cv:{CAND}", REC)))
        docs = [c for c in env.ctx.bot.session.calls
                if type(c).__name__ == "SendDocument" and c.chat_id == REC]
        assert docs, "CV должен уйти рекрутеру"
        async with env.sessions() as s:
            # очки дневного бюджета не потрачены
            assert await repo.search_shown_today(s, REC) == 0
            assert await repo.media_paid_today(s, "cv", REC, CAND) is True
            assert await repo.media_paid_today(s, "vid", REC, CAND) is True


# ---------------------------------------------------------------- «Мои вакансии»

class TestMyVacanciesCounter:
    async def test_counter_visible(self, env, sessions):
        vid = await _mk_recruiter_vacancy(sessions)
        async with sessions() as s:
            for uid in (11, 12):
                await repo.upsert_user(s, uid, f"u{uid}")
                await repo.add_application(s, uid, vid)
            await s.commit()
        await feed(env, upd(1, message=msg("/myvacancies", REC)))
        text = [t for t in tgmock.sent_texts(env.main_bot)
                if "Мои вакансии" in t][-1]
        assert "📨 2" in text

    async def test_zero_counter_hidden(self, env, sessions):
        await _mk_recruiter_vacancy(sessions)
        await feed(env, upd(1, message=msg("/myvacancies", REC)))
        text = [t for t in tgmock.sent_texts(env.main_bot)
                if "Мои вакансии" in t][-1]
        assert "📨" not in text


# ---------------------------------------------------------------- репозиторий и TTL

class TestApplicationRepo:
    async def test_counts_group_by(self, session):
        await repo.upsert_user(session, 11, "a")
        await repo.upsert_user(session, 12, "b")
        await repo.upsert_user(session, 13, "c")
        v1 = await repo.insert_parsed_vacancy(
            session, make_pv(external_id="tg:cnt/1", title="Cnt Job One"))
        v2 = await repo.insert_parsed_vacancy(
            session, make_pv(external_id="tg:cnt/2", title="Cnt Job Two"))
        await session.flush()
        for uid, vid in ((11, v1.id), (12, v1.id), (13, v2.id)):
            assert await repo.add_application(session, uid, vid) is True
        counts = await repo.application_counts(session, [v1.id, v2.id])
        assert counts == {v1.id: 2, v2.id: 1}
        assert await repo.application_counts(session, []) == {}
        # повторная вставка — False (PK)
        assert await repo.add_application(session, 11, v1.id) is False

    async def test_applications_today_window(self, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 21, "x")
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:win/1", title="Window Job"))
            v2 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:win/2", title="Window Job Two"))
            await s.flush()
            await repo.add_application(s, 21, v.id)
            # старый отклик (25 часов назад) в лимит не попадает
            s.add(VacancyApplication(
                user_id=21, vacancy_id=v2.id,
                created_at=utcnow() - timedelta(hours=25)))
            await s.flush()
            assert await repo.applications_today(s, 21) == 1

    async def test_ttl_cleanup_removes_applications(self, sessions):
        """Отклики удаляются вместе с вакансиями (порядок FK проверяет PG)."""
        async with sessions() as s:
            await repo.upsert_user(s, 31, "a")
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:ttl/1", title="TTL Job",
                           posted_days_ago=30))
            await s.flush()
            await repo.add_application(s, 31, v.id)
            await s.commit()
        async with sessions() as s:
            removed = await repo.delete_expired_vacancies(s, ttl_days=21)
            await s.commit()
            assert removed == 1
            assert await s.scalar(select(VacancyApplication)) is None
