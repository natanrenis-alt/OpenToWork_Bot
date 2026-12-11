"""БЛОК F (новое ТЗ): интерфейс и админ-статистика.

F1 — постоянная reply-клавиатура (кнопки не перехватывают визарды),
экраны навигации редактируются на месте (safe_edit); F2 — расширенная
статистика админа через единый render_stats.
"""
from aiogram.methods import EditMessageText, SendMessage

from app import repo
from app.handlers.candidate import CandW
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd
from tests.test_block_a import ABOUT, run_candidate_wizard
from tests.test_repo import make_pv

ADMIN = 8111750343


def _last_reply_kb(env):
    kbs = [c.reply_markup for c in tgmock.calls_of(env.main_bot, SendMessage)
           if c.reply_markup and hasattr(c.reply_markup, "keyboard")]
    return kbs[-1] if kbs else None


def _flat_reply(kb) -> list[str]:
    return [b.text for row in kb.keyboard for b in row]


class TestReplyKeyboard:
    async def test_menu_carries_persistent_keyboard(self, env):
        """F1.1: после show_main_menu — постоянная reply-клавиатура."""
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        kb = _last_reply_kb(env)
        assert kb is not None
        assert _flat_reply(kb) == ["🔎 Вакансии", "👤 Профиль",
                                   "⚙️ Настройки", "☰ Меню"]

    async def test_recruiter_gets_second_row(self, env, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_recruiter(s, 42, display_name="R", contact="@r_hr")
            await s.commit()
        await feed(env, upd(1, message=msg("/start", 42)))
        kb = _last_reply_kb(env)
        assert _flat_reply(kb) == ["🔎 Вакансии", "👤 Профиль",
                                   "⚙️ Настройки", "☰ Меню",
                                   "📋 Разместить", "🔎 Кандидаты"]

    async def test_buttons_do_not_intercept_wizard(self, env):
        """StateFilter(None): посреди визарда текст кнопки уходит в анкету,
        а не в навигацию."""
        # v2.2 T5: должность спрашивает дополнение анкеты — входим в него
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(19, callback_query=cbq("cand_consent:yes", 42)))  # T5
        await feed(env, upd(20, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(21, callback_query=cbq("crdone", 42)))
        await feed(env, upd(22, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(23, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(24, callback_query=cbq("fq:daily", 42)))
        await feed(env, upd(25, callback_query=cbq("cand_extra:start", 42)))
        assert await get_state(env, 42) == CandW.title.state
        # «🔎 Вакансии» в состоянии CandW.title — это просто текст шага
        await feed(env, upd(3, message=msg("🔎 Вакансии", 42)))
        assert await get_state(env, 42) == CandW.about.state  # записано как должность
        # навигация по вакансиям не запускалась
        assert not any("Вакансий по вашему профилю" in t
                       for t in tgmock.sent_texts(env.main_bot))

    async def test_vacancies_button_shows_feed(self, env, sessions):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:f/1", title="Reply Kb Python Job"))
            await repo.decide_vacancy(s, v.id, True, 1)
            # v1.7 T5: лента листается по срезу approved_at <= anchor
            # (целые секунды), поэтому «давно одобренную» вакансию сдвигаем
            # на пару секунд назад — как в реальной выдаче
            from datetime import timedelta

            from app.models import utcnow

            v.approved_at = utcnow() - timedelta(seconds=2)
            await s.commit()
        await feed(env, upd(19, message=msg("🔎 Вакансии", 42)))
        assert any("Reply Kb Python Job" in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_profile_button(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, message=msg("👤 Профиль", 42)))
        assert any("Ваш профиль" in t for t in tgmock.sent_texts(env.main_bot))

    async def test_settings_button(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, message=msg("⚙️ Настройки", 42)))
        assert any("Настройки" in t for t in tgmock.sent_texts(env.main_bot))
        datas = [d for kb in tgmock.sent_markups(env.main_bot)
                 if hasattr(kb, "inline_keyboard")
                 for d in [b.callback_data for row in kb.inline_keyboard for b in row]]
        assert "settings:roles" in datas

    async def test_menu_button(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        n_before = len(tgmock.sent_texts(env.main_bot))
        await feed(env, upd(19, message=msg("☰ Меню", 42)))
        assert len(tgmock.sent_texts(env.main_bot)) > n_before
        assert any("Меню кандидата" in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_post_and_candidates_buttons(self, env, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_recruiter(s, 42, display_name="R", contact="@r_hr")
            await s.commit()
        await feed(env, upd(1, message=msg("📋 Разместить", 42)))
        assert await get_state(env, 42) == "VacW:mode"
        assert any("Как удобнее" in t for t in tgmock.sent_texts(env.main_bot))
        # посреди визарда кнопка «Кандидаты» НЕ перехватывает (StateFilter)
        await feed(env, upd(2, message=msg("🔎 Кандидаты", 42)))
        assert await get_state(env, 42) == "VacW:mode"
        # после отмены — работает
        await feed(env, upd(3, message=msg("/cancel", 42)))
        await feed(env, upd(4, message=msg("🔎 Кандидаты", 42)))
        assert await get_state(env, 42) == "Search:query"


class TestScreensEditInPlace:
    async def test_menu_main_edits(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        n_send = len(tgmock.calls_of(env.main_bot, SendMessage))
        await feed(env, upd(19, callback_query=cbq("menu:main", 42)))
        edits = tgmock.calls_of(env.main_bot, EditMessageText)
        assert edits  # отредактировано на месте
        assert len(tgmock.calls_of(env.main_bot, SendMessage)) == n_send

    async def test_settings_open_edits(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        n_send = len(tgmock.calls_of(env.main_bot, SendMessage))
        await feed(env, upd(19, callback_query=cbq("settings:open", 42)))
        assert tgmock.calls_of(env.main_bot, EditMessageText)
        assert len(tgmock.calls_of(env.main_bot, SendMessage)) == n_send

    async def test_admin_panel_and_stats_edit(self, env):
        await feed(env, upd(1, callback_query=cbq("adm:panel", ADMIN)))
        assert tgmock.calls_of(env.main_bot, EditMessageText)
        n_edits = len(tgmock.calls_of(env.main_bot, EditMessageText))
        await feed(env, upd(2, callback_query=cbq("adm:stats", ADMIN)))
        assert len(tgmock.calls_of(env.main_bot, EditMessageText)) > n_edits

    async def test_admin_channels_edits(self, env):
        await feed(env, upd(1, callback_query=cbq("adm:channels", ADMIN)))
        assert tgmock.calls_of(env.main_bot, EditMessageText)

    async def test_safe_edit_falls_back_on_error(self, env):
        """Нередактируемое сообщение — fallback на новое (F1.2)."""
        from types import SimpleNamespace

        from aiogram.exceptions import TelegramBadRequest

        from app.handlers.common import safe_edit

        answered: list[str] = []

        class FakeMessage:
            async def edit_text(self, *a, **kw):
                raise TelegramBadRequest(method="",
                                         message="message can't be edited")

            async def answer(self, text, **kw):
                answered.append(text)

        cb = SimpleNamespace(message=FakeMessage())
        await safe_edit(cb, "новый текст")
        assert answered == ["новый текст"]  # fallback отправил новое сообщение


class TestAdminStats:
    async def _seed(self, sessions):
        from datetime import timedelta

        from app.models import utcnow
        async with sessions() as s:
            await repo.upsert_user(s, 1, "u1")
            await repo.set_verified(s, 1)
            old = await repo.upsert_user(s, 2, "u2")
            old.created_at = utcnow() - timedelta(days=3)
            await repo.mark_blocked(s, 2, True)
            await repo.upsert_user(s, 3, "u3")
            await repo.set_banned(s, 3, True)
            # T6: FK на PG — кандидат живёт у реального юзера; created_at
            # сдвинут назад, чтобы не менять счётчики «новых за 24ч/7д»
            u7 = await repo.upsert_user(s, 7, "u7")
            u7.created_at = utcnow() - timedelta(days=3)
            await repo.set_candidate(s, 7, display_name="C", title="Dev",
                                     about=ABOUT, roles=["python"])
            v1 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="st:1", title="Stats Python Job One"))
            v2 = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="st:2", title="Stats Python Job Two"))
            await repo.decide_vacancy(s, v1.id, True, 1)
            await repo.decide_vacancy(s, v2.id, True, 1)
            await repo.add_sent(s, 7, v1.id, "instant")
            await repo.add_sent(s, 7, v2.id, "browse")
            await repo.toggle_vacancy_like(s, 1, v1.id)
            await s.commit()
            return v1.id

    async def test_stats_fields(self, sessions):
        await self._seed(sessions)
        async with sessions() as s:
            stats = await repo.admin_stats(s)
        assert stats["users_new_24h"] == 2   # u1 (blocked) + u3 (banned)
        assert stats["users_new_7d"] == 4    # + u2 и u7 трёхдневной давности (T6: FK)
        assert stats["verified"] == 1        # u1 (фикстура env не используется)
        assert stats["blocked"] == 1
        assert stats["banned"] == 1
        assert stats["sent_24h"] == 2
        assert stats["sent_by_via"] == {"instant": 1, "browse": 1}
        assert stats["likes_24h"] == 1

    async def test_render_stats_short_and_full(self, sessions):
        from app.handlers.admin import render_stats
        await self._seed(sessions)
        async with sessions() as s:
            stats = await repo.admin_stats(s)
        short = render_stats(stats, short=True)
        full = render_stats(stats)
        assert "Доставок за 24ч" not in short  # панель — короткая версия
        assert "Доставок за 24ч" in full
        assert "инстант 1" in full and "лента 1" in full
        assert "за 24ч, +" in short  # новые пользователи видны и в панели

    async def test_panel_and_stats_share_render(self, env, sessions):
        """F2: adm:panel и adm:stats используют один render_stats."""
        await self._seed(sessions)
        await feed(env, upd(1, callback_query=cbq("adm:panel", ADMIN)))
        panel_texts = [e.text for e in
                       tgmock.calls_of(env.main_bot, EditMessageText)]
        assert any("OpenToWork — статистика" in t for t in panel_texts)
        await feed(env, upd(2, callback_query=cbq("adm:stats", ADMIN)))
        stats_texts = [e.text for e in
                       tgmock.calls_of(env.main_bot, EditMessageText)]
        assert any("Открытых репортов" in t for t in stats_texts)
        assert not any("Открытых репортов" in t for t in panel_texts)
