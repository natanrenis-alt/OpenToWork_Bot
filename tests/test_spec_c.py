"""БЛОК C (новое ТЗ): рекрутеры и предложка.

C1 — быстрая публикация вакансии целым текстом; C2 — лимиты и «Мои
вакансии» (закрытие, причины отклонений, уведомления); C3 — причины
отклонения и правка ролей в карточке модерации; C4 — автоодобрение
доверенных источников; C5 — чат модерации MODERATION_CHAT_ID.
"""
from aiogram.methods import EditMessageReplyMarkup, EditMessageText, SendMessage
from sqlalchemy import select

from app import repo, texts
from app.config import Config
from app.models import Vacancy
from app.runner import _detach_routers, build_admin_dispatcher
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

ADMIN = 8111750343

QUICK_VACANCY = (
    "Senior Python Developer в компанию Acme\n"
    "Удалённо, 3000-5000$.\n"
    "Опыт от 3 лет, FastAPI, PostgreSQL.\n"
    "Оформление, оплачиваемый отпуск.\n"
    "Отклик: @quick_hr"
)


def _mk_recruiter(sessions, uid=42, contact="@anna_hr"):
    from app import repo as repo_mod

    async def _make():
        async with sessions() as s:
            await repo_mod.upsert_user(s, uid, f"u{uid}")
            await repo_mod.set_recruiter(s, uid, display_name="Anna",
                                         company="Acme", contact=contact)
            await s.commit()
    return _make()


# ---------------------------------------------------------------- C1

class TestQuickPublish:
    async def test_mode_choice_first(self, env, sessions):
        await _mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/post", 42)))
        assert await get_state(env, 42) == "VacW:mode"
        assert any("Как удобнее" in t for t in tgmock.sent_texts(env.main_bot))
        datas = [d for kb in tgmock.sent_markups(env.main_bot)
                 for d in [b.callback_data for row in kb.inline_keyboard for b in row]]
        assert "vmode:text" in datas and "vmode:steps" in datas

    async def test_quick_text_flow_with_contact(self, env, sessions):
        """Текст с контактом → сразу превью → отправка на модерацию."""
        await _mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/post", 42)))
        await feed(env, upd(2, callback_query=cbq("vmode:text", 42)))
        assert await get_state(env, 42) == "VacW:paste"
        await feed(env, upd(3, message=msg(QUICK_VACANCY, 42)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any("Превью вакансии" in t for t in sent)
        assert any("Senior Python Developer" in t for t in sent)
        datas = [d for kb in tgmock.sent_markups(env.main_bot)
                 for d in [b.callback_data for row in kb.inline_keyboard for b in row]]
        assert {"vp:go", "vp:title", "vp:cancel"} <= set(datas)
        assert await get_state(env, 42) == "VacW:preview"
        # отправка на модерацию
        await feed(env, upd(4, callback_query=cbq("vp:go", 42)))
        async with env.sessions() as s:
            vacs = (await s.scalars(select(Vacancy))).all()
            assert len(vacs) == 1
            v = vacs[0]
            assert v.status == "pending"
            assert v.author_user_id == 42
            assert v.contact_value == "quick_hr"
            assert "Python" in v.title

    async def test_quick_text_asks_contact_when_missing(self, env, sessions):
        await _mk_recruiter(sessions)
        no_contact = ("Senior Python Developer в Acme\nУдалённо, 3000$.\n"
                      "Опыт от 3 лет, Django и DRF, тесты, ревью.\n"
                      "Оформление по ТК, отпуск 28 дней.\nУчебный бюджет.")
        await feed(env, upd(1, message=msg("/post", 42)))
        await feed(env, upd(2, callback_query=cbq("vmode:text", 42)))
        await feed(env, upd(3, message=msg(no_contact, 42)))
        assert await get_state(env, 42) == "VacW:qcontact"
        assert any("не нашёлся" in t for t in tgmock.sent_texts(env.main_bot))
        # мусор не принимается (B3), валидный контакт — принят
        await feed(env, upd(4, message=msg("позвоните мне", 42)))
        assert any(texts.CONTACT_INVALID in t
                   for t in tgmock.sent_texts(env.main_bot))
        await feed(env, upd(5, message=msg("https://t.me/manual_hr", 42)))
        assert await get_state(env, 42) == "VacW:preview"
        await feed(env, upd(6, callback_query=cbq("vp:go", 42)))
        async with env.sessions() as s:
            v = (await s.scalars(select(Vacancy))).all()[0]
            assert v.contact_value == "manual_hr"

    async def test_quick_text_too_short(self, env, sessions):
        await _mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/post", 42)))
        await feed(env, upd(2, callback_query=cbq("vmode:text", 42)))
        await feed(env, upd(3, message=msg("короткий текст", 42)))
        assert any("100 символов" in t for t in tgmock.sent_texts(env.main_bot))
        assert await get_state(env, 42) == "VacW:paste"

    async def test_quick_title_edit(self, env, sessions):
        await _mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/post", 42)))
        await feed(env, upd(2, callback_query=cbq("vmode:text", 42)))
        await feed(env, upd(3, message=msg(QUICK_VACANCY, 42)))
        await feed(env, upd(4, callback_query=cbq("vp:title", 42)))
        assert await get_state(env, 42) == "VacW:qtitle"
        await feed(env, upd(5, message=msg("Lead Python Engineer", 42)))
        assert any("Lead Python Engineer" in t
                   for t in tgmock.sent_texts(env.main_bot))
        await feed(env, upd(6, callback_query=cbq("vp:go", 42)))
        async with env.sessions() as s:
            v = (await s.scalars(select(Vacancy))).all()[0]
            assert v.title == "Lead Python Engineer"

    async def test_quick_cancel(self, env, sessions):
        await _mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/post", 42)))
        await feed(env, upd(2, callback_query=cbq("vmode:text", 42)))
        await feed(env, upd(3, message=msg(QUICK_VACANCY, 42)))
        await feed(env, upd(4, callback_query=cbq("vp:cancel", 42)))
        assert await get_state(env, 42) is None
        async with env.sessions() as s:
            assert (await s.scalars(select(Vacancy))).all() == []

    async def test_steps_mode_still_works(self, env, sessions):
        await _mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/post", 42)))
        await feed(env, upd(2, callback_query=cbq("vmode:steps", 42)))
        assert await get_state(env, 42) == "VacW:title"
        assert any("Шаг 1/8" in t for t in tgmock.sent_texts(env.main_bot))


# ---------------------------------------------------------------- C2

class TestRecruiterLimits:
    async def _seed_vacancies(self, sessions, n, status="pending", tag="a"):
        async with sessions() as s:
            ids = []
            for i in range(n):
                v = await repo.insert_parsed_vacancy(
                    s, make_pv(external_id=f"lim:{tag}{status}{i}",
                               title=f"Limit Dev {tag}{status}{i}"))
                v.author_user_id = 42
                if status == "approved":
                    await repo.decide_vacancy(s, v.id, True, 1)
                ids.append(v.id)
            await s.commit()
            return ids

    async def test_pending_limit_blocks_new_post(self, env, sessions):
        await _mk_recruiter(sessions)
        await self._seed_vacancies(sessions, 5, tag="b")
        await feed(env, upd(1, message=msg("/post", 42)))
        assert any("5" in t and "лимит" in t.lower()
                   for t in tgmock.sent_texts(env.main_bot))
        assert await get_state(env, 42) is None  # визард не начался

    async def test_day_limit_blocks(self, env, sessions):
        await _mk_recruiter(sessions)
        # 10 отправок за 24ч (все одобрены — pending чист, сработает лимит суток)
        await self._seed_vacancies(sessions, 10, status="approved", tag="a")
        await feed(env, upd(1, message=msg("/post", 42)))
        assert any("исчерпан" in t for t in tgmock.sent_texts(env.main_bot))
        assert await get_state(env, 42) is None

    async def test_closed_not_counted(self, env, sessions):
        await _mk_recruiter(sessions)
        ids = await self._seed_vacancies(sessions, 5, tag="c")
        # одну закрыли — лимит pending освобождается
        async with sessions() as s:
            await repo.close_recruiter_vacancy(s, 42, ids[0])
            await s.commit()
        await feed(env, upd(1, message=msg("/post", 42)))
        assert await get_state(env, 42) == "VacW:mode"  # пустили

    async def test_admin_without_limits(self, env, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, ADMIN, "admin")
            await repo.set_recruiter(s, ADMIN, display_name="Admin Rec",
                                     contact="@admin_hr")
            await s.commit()
        await self._seed_vacancies(sessions, 5, tag="d")  # author 42, не админ
        await feed(env, upd(1, message=msg("/post", ADMIN)))
        assert await get_state(env, ADMIN) == "VacW:mode"


class TestMyVacancies:
    async def _seed(self, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_recruiter(s, 42, display_name="R", contact="@r")
            v1 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="my:1", title="Pending Job One",
                           roles_blob="Python"))
            v1.author_user_id = 42
            v2 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="my:2", title="Approved Job Two",
                           roles_blob="Python"))
            v2.author_user_id = 42
            await repo.decide_vacancy(s, v2.id, True, 1)
            v3 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="my:3", title="Rejected Job Three",
                           roles_blob="Python"))
            v3.author_user_id = 42
            await repo.decide_vacancy(s, v3.id, False, 1, note="Дубликат")
            await s.commit()
            return [v1.id, v2.id, v3.id]

    async def test_list_with_statuses_and_note(self, env, sessions):
        await self._seed(sessions)
        await feed(env, upd(1, message=msg("/myvacancies", 42)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert "на модерации" in joined
        assert "опубликована" in joined
        assert "отклонена" in joined
        assert "Дубликат" in joined  # rejection_note виден рекрутеру
        datas = [d for kb in tgmock.sent_markups(env.main_bot)
                 for d in [b.callback_data for row in kb.inline_keyboard for b in row]]
        assert any(d.startswith("myvac:close:") for d in datas)

    async def test_close_approved(self, env, sessions):
        ids = await self._seed(sessions)
        await feed(env, upd(1, callback_query=cbq(f"myvac:close:{ids[1]}", 42)))
        async with sessions() as s:
            v = await repo.get_vacancy(s, ids[1])
            assert v.status == "closed"
        # закрытая не видна кандидатам
        async with sessions() as s:
            assert (await s.scalars(
                select(Vacancy).where(Vacancy.status == "approved"))).all() == []

    async def test_close_foreign_vacancy_denied(self, env, sessions):
        ids = await self._seed(sessions)
        await feed(env, upd(1, callback_query=cbq(f"myvac:close:{ids[0]}", 100)))
        async with sessions() as s:
            assert (await repo.get_vacancy(s, ids[0])).status == "pending"

    async def test_pagination(self, env, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_recruiter(s, 42, display_name="R", contact="@r")
            for i in range(12):
                v = await repo.insert_parsed_vacancy(
                    s, make_pv(external_id=f"pg:{i}", title=f"Page Job {i}"))
                v.author_user_id = 42
            await s.commit()
        await feed(env, upd(1, message=msg("/myvacancies", 42)))
        datas = [d for kb in tgmock.sent_markups(env.main_bot)
                 for d in [b.callback_data for row in kb.inline_keyboard for b in row]]
        assert "myvac:page:10" in datas
        await feed(env, upd(2, callback_query=cbq("myvac:page:10", 42)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert "всего 12" in joined

    async def test_recruiter_notified_on_decision(self, env, sessions):
        """C2.3: решение модератора приходит рекрутеру в основной бот."""
        ids = await self._seed(sessions)
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{ids[0]}:ok", ADMIN,
                                  message=msg("card", ADMIN))))
        texts42 = [t for t in tgmock.sent_texts(env.main_bot)
                   if "опубликована" in t]
        assert any("Pending Job One" in t for t in texts42)
        # отклонение с причиной — нужна ещё pending-вакансия
        async with sessions() as s:
            v4 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="my:4", title="Second Pending Four"))
            v4.author_user_id = 42
            await s.commit()
            vid4 = v4.id
        await adp.feed_update(env.admin_bot, upd(
            2, callback_query=cbq(f"mod:{vid4}:no", ADMIN,
                                  message=msg("card", ADMIN))))
        await adp.feed_update(env.admin_bot, upd(
            3, callback_query=cbq(f"modr:{vid4}:spam", ADMIN,
                                  message=msg("card", ADMIN))))
        rejected = [t for t in tgmock.sent_texts(env.main_bot)
                    if "отклонена" in t]
        assert any("Second Pending Four" in t for t in rejected)
        assert any("Спам" in t for t in rejected)

    async def test_notification_swallows_forbidden(self, env, sessions,
                                                   monkeypatch):
        """Заблокировавший бот рекрутер не роняет колбэк модерации (C2.3)."""
        from aiogram.exceptions import TelegramForbiddenError

        ids = await self._seed(sessions)

        def _forbid(bot, method):
            if getattr(method, "chat_id", None) == 42:
                raise TelegramForbiddenError(
                    method=method, message="bot was blocked by the user")
            return bot.session._default(bot, method)

        env.main_bot.session.results[SendMessage] = _forbid
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{ids[0]}:ok", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            assert (await repo.get_vacancy(s, ids[0])).status == "approved"


# ---------------------------------------------------------------- C3

class TestModerationRejectReasons:
    async def _seed(self, sessions):
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="c3:1", title="Reason Dev"))
            await s.commit()
            return v.id

    def _adp(self, env):
        _detach_routers()
        return build_admin_dispatcher(env.ctx)

    async def test_no_shows_reasons_not_reject(self, env, sessions):
        vid = await self._seed(sessions)
        adp = self._adp(env)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:no", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            assert (await repo.get_vacancy(s, vid)).status == "pending"
        edits = tgmock.calls_of(env.admin_bot, EditMessageReplyMarkup)
        datas = [b.callback_data for e in edits if e.reply_markup
                 for row in e.reply_markup.inline_keyboard for b in row]
        for code in ("nocontact", "spam", "dup", "notvac", "none"):
            assert f"modr:{vid}:{code}" in datas, code

    async def test_reason_goes_to_note(self, env, sessions):
        vid = await self._seed(sessions)
        adp = self._adp(env)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"modr:{vid}:nocontact", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "rejected"
            assert v.rejection_note == "Нет контакта"

    async def test_no_reason_keeps_note_empty(self, env, sessions):
        vid = await self._seed(sessions)
        adp = self._adp(env)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"modr:{vid}:none", ADMIN,
                                  message=msg("card", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "rejected"
            assert v.rejection_note == ""


class TestModerationRoles:
    async def _seed(self, sessions, with_roles=True):
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="c32:1", title="Roles Dev",
                           roles_blob="python" if with_roles else ""))
            if not with_roles:
                v.roles = []
            await s.commit()
            return v.id

    def _adp(self, env):
        _detach_routers()
        return build_admin_dispatcher(env.ctx)

    async def test_moderation_kb_has_roles_button(self):
        from app.keyboards import moderation_kb
        datas = [b.callback_data for row in
                 moderation_kb(5).inline_keyboard for b in row]
        assert datas == ["mod:5:ok", "mod:5:no", "mro:5"]

    async def test_roles_edit_flow(self, env, sessions):
        vid = await self._seed(sessions, with_roles=False)
        adp = self._adp(env)
        # карточка без ролей помечена предупреждением
        from app.adminbot import render_moderation_card
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert "роли не определены" in await render_moderation_card(v)
        # открываем выбор ролей
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mro:{vid}", ADMIN,
                                  message=msg("card", ADMIN))))
        datas = [d for kb in tgmock.sent_markups(env.admin_bot)
                 for d in [b.callback_data for row in kb.inline_keyboard for b in row]]
        assert f"mr:{vid}:python:0" in datas
        assert f"mrd:{vid}" in datas
        # выбираем роль и завершаем
        await adp.feed_update(env.admin_bot, upd(
            2, callback_query=cbq(f"mr:{vid}:python:0", ADMIN,
                                  message=msg("roles", ADMIN))))
        await adp.feed_update(env.admin_bot, upd(
            3, callback_query=cbq(f"mrd:{vid}", ADMIN,
                                  message=msg("roles", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.roles == ["python"]
        # после «Готово» клавиатура карточки вернулась
        edits = [e for e in tgmock.calls_of(env.admin_bot, EditMessageText)
                 if e.reply_markup]
        datas = [b.callback_data for e in edits
                 for row in e.reply_markup.inline_keyboard for b in row]
        assert "mro" in " ".join(datas)  # вернулись кнопки модерации

    async def test_roles_admin_only(self, env, sessions):
        vid = await self._seed(sessions)
        adp = self._adp(env)  # noqa: F841 — читаемость сценария
        adp = self._adp(env)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mro:{vid}", 999,
                                  message=msg("card", 999))))
        async with sessions() as s:
            assert (await repo.get_vacancy(s, vid)).roles != []


# ---------------------------------------------------------------- C4 + C5

class TestAutoApprove:
    async def test_channel_with_flag_auto_approves(self, session):
        async with session.begin():
            from app.models import Channel
            session.add(Channel(name="trusted_src", auto_approve=True))
        pv = make_pv(external_id="tg:trusted/1", source="channel:trusted_src")
        v = await repo.insert_parsed_vacancy(session, pv, auto_approve=True)
        assert v is not None
        assert v.status == "approved"
        assert v.approved_at and v.pushed_at
        assert v.decided_by == 0

    async def test_no_roles_goes_to_pending(self, session, monkeypatch):
        from app import repo as repo_mod

        async with session.begin():
            from app.models import Channel
            session.add(Channel(name="trusted2", auto_approve=True))
        # вакансия без ролей: теггинг не нашёл ничего
        monkeypatch.setattr(repo_mod, "tag_vacancy_roles",
                            lambda *a, **k: [])
        pv = make_pv(external_id="tg:trusted/9", source="channel:trusted2")
        v = await repo.insert_parsed_vacancy(session, pv, auto_approve=True)
        assert v.status == "pending"

    async def test_recruiter_always_pending(self, session):
        pv = make_pv(external_id="rec:x/1", source="recruiter",
                     title="Manual Python Job")
        v = await repo.insert_parsed_vacancy(session, pv, auto_approve=True)
        assert v.status == "pending"  # рекрутерские не автоодобряются

    async def test_admin_toggle_button(self, env, sessions):
        async with sessions() as s:
            from app.models import Channel
            s.add(Channel(name="toggle_me"))
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("adm:ch:auto:toggle_me", ADMIN)))
        async with sessions() as s:
            ch = await repo.get_channel(s, "toggle_me")
            assert ch.auto_approve is True
        await feed(env, upd(2, callback_query=cbq("adm:ch:auto:toggle_me", ADMIN)))
        async with sessions() as s:
            ch = await repo.get_channel(s, "toggle_me")
            assert ch.auto_approve is False

    async def test_hirify_auto_approve_flag(self, session):
        pv = make_pv(external_id="hirify:77", source="hirify")
        v = await repo.insert_parsed_vacancy(session, pv, auto_approve=True)
        assert v.status == "approved"


class TestModerationChatId:
    def test_chat_id_overrides_first_admin(self):
        cfg = Config(bot_token="1:t", admin_bot_token="2:t",
                     admin_ids=(111, 222), moderation_chat_id=-100123)
        assert cfg.admin_chat_id == -100123

    def test_fallback_to_first_admin(self):
        cfg = Config(bot_token="1:t", admin_bot_token="2:t",
                     admin_ids=(111, 222))
        assert cfg.admin_chat_id == 111
