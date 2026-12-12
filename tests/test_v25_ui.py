"""v2.5: UI-полиш — живые даты, бейдж источника, «Подошло вам»,
акцентные кнопки конверсии, CTA из пустых экранов, счётчик «Понравившихся».

Юнит-часть (даты/бейдж/хинт/стили) + интеграция пустых экранов через
мок-диспетчер: кнопка действия появляется в том же сообщении, что и
текст пустого экрана.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram.methods import SendMessage

from app import repo, texts
from app.cards import (_fmt_when, _source_badge, vacancy_card_html,
                       vacancy_match_hint)
from app.keyboards import (application_decision_kb, apply_confirm_kb,
                           gate_kb, vacancy_actions_kb)
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_cards import make_candidate, make_vacancy
from tests.test_repo import make_pv

MSK = ZoneInfo("Europe/Moscow")
UID = 42


def _buttons(kb) -> list[tuple[str, str | None]]:
    """[(callback_data, style)] — плоский список кнопок клавиатуры."""
    return [(b.callback_data, getattr(b, "style", None))
            for row in kb.inline_keyboard for b in row]


def _posted(now_msk: datetime, **kw) -> datetime:
    """Наивный UTC posted_at, отстоящий от now_msk на kw (дни/часы)."""
    return (now_msk - timedelta(**kw)).astimezone(
        timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- даты

class TestFmtWhen:
    NOW = datetime(2026, 12, 13, 12, 0, tzinfo=MSK)

    def test_today(self):
        assert _fmt_when(_posted(self.NOW, hours=5), self.NOW) == "сегодня"

    def test_today_msk_boundary(self):
        # 22:00 12-го по UTC = 01:00 13-го по МСК — «сегодня», хоть
        # календарная дата UTC у публикации вчерашняя
        posted = datetime(2026, 12, 12, 22, 0)  # наивный UTC
        assert _fmt_when(posted, self.NOW) == "сегодня"

    def test_yesterday(self):
        assert _fmt_when(_posted(self.NOW, days=1, hours=3), self.NOW) == "вчера"

    def test_days_ago_plural(self):
        assert _fmt_when(_posted(self.NOW, days=2), self.NOW) == "2 дня назад"
        assert _fmt_when(_posted(self.NOW, days=4), self.NOW) == "4 дня назад"
        assert _fmt_when(_posted(self.NOW, days=5), self.NOW) == "5 дней назад"
        assert _fmt_when(_posted(self.NOW, days=6), self.NOW) == "6 дней назад"

    def test_week_and_older_is_date(self):
        assert _fmt_when(_posted(self.NOW, days=7), self.NOW) == "06.12.2026"
        assert _fmt_when(None, self.NOW) == ""

    def test_future_clock_skew_is_today(self):
        # часы источника убежали вперёд — не показываем «минус N дней»
        assert _fmt_when(_posted(self.NOW, hours=-2), self.NOW) == "сегодня"


# ---------------------------------------------------------------- бейдж источника

class TestSourceBadge:
    def test_channel(self):
        v = make_vacancy(source="channel:remote_job")
        assert _source_badge(v) == "📡 @remote_job"

    def test_hirify(self):
        assert _source_badge(make_vacancy(source="hirify")) == "🔗 hirify"

    def test_recruiter(self):
        assert _source_badge(make_vacancy(source="recruiter")) == "🧑‍💼 рекрутер"
        assert _source_badge(
            make_vacancy(source="", author_user_id=7)) == "🧑‍💼 рекрутер"

    def test_unknown_empty(self):
        assert _source_badge(make_vacancy(source="")) == ""

    def test_footer_contains_badge_and_live_date(self):
        v = make_vacancy(source="channel:remote_job",
                         posted_at=datetime.now(timezone.utc)
                         .replace(tzinfo=None) - timedelta(days=2))
        html = vacancy_card_html(v)
        assert "📡 @remote_job" in html
        assert "2 дня назад" in html


# ---------------------------------------------------------------- «Подошло вам»

class TestMatchHint:
    def test_shared_roles_and_grade(self):
        v = make_vacancy(roles=["python", "backend"], grade="senior")
        hint = vacancy_match_hint(make_candidate(roles=["python"]), v)
        assert hint == "🎯 Подошло вам: Python Developer · Senior"

    def test_cap_three_roles(self):
        v = make_vacancy(roles=["python", "backend", "frontend", "qa"],
                         grade="")
        c = make_candidate(roles=["python", "backend", "frontend", "qa"])
        hint = vacancy_match_hint(c, v)
        assert hint.count("·") == 2  # три роли, четвёртая — «+»
        assert hint.endswith("+")
        assert "QA" not in hint

    def test_want_all_fallback(self):
        v = make_vacancy(roles=["python"], grade="")
        hint = vacancy_match_hint(make_candidate(roles=["qa"]), v)
        assert hint == "🎯 Свежая вакансия под ваш профиль"

    def test_hint_is_first_line_and_escaped(self):
        v = make_vacancy(roles=["python"], grade="senior")
        html = vacancy_card_html(
            v, match_hint='🎯 Подошло вам: <b>Python</b> & Co')
        first = html.split("\n")[0]
        assert first == "<i>🎯 Подошло вам: &lt;b&gt;Python&lt;/b&gt; &amp; Co</i>"
        assert "<b>Senior Python Developer</b>" in html  # заголовок на месте

    def test_no_hint_no_ribbon(self):
        html = vacancy_card_html(make_vacancy())
        assert "Подошло вам" not in html


# ---------------------------------------------------------------- акцентные кнопки

class TestAccentButtons:
    def test_gate_check_is_primary(self):
        assert ("gate:check", "primary") in _buttons(gate_kb("ch", "chat"))

    def test_apply_confirm_send_is_primary(self):
        btns = dict(_buttons(apply_confirm_kb(5)))
        assert btns["apply_ok:5"] == "primary"
        assert btns["apply_no"] is None  # отмена — нейтральная

    def test_application_invite_is_primary(self):
        btns = dict(_buttons(application_decision_kb(5, 9)))
        assert btns["appl:inv:5:9"] == "primary"
        assert btns["appl:dec:5:9"] is None

    def test_regular_buttons_stay_neutral(self):
        # лайк/репорт — не точки конверсии, акцента не получают
        assert all(style is None for _, style in
                   _buttons(vacancy_actions_kb(1, 3)))


# ---------------------------------------------------------------- CTA пустых экранов

def _last_msg_with(bot, text_part: str) -> SendMessage:
    """SendMessage, чей текст содержит text_part (последний такой)."""
    for call in reversed(tgmock.calls_of(bot, SendMessage)):
        if text_part in (call.text or ""):
            return call
    raise AssertionError(f"сообщение с «{text_part}» не отправлено")


def _markup_datas(call: SendMessage) -> list[str]:
    kb = call.reply_markup
    return [b.callback_data for row in kb.inline_keyboard for b in row] if kb else []


class TestEmptyCta:
    async def test_myvac_empty_has_post_cta(self, env, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, UID, "u42", "Т")
            await repo.set_recruiter(s, UID, display_name="Anna",
                                     company="Acme", contact="@anna_hr")
            await s.commit()
        await feed(env, upd(1, message=msg("/myvacancies", UID)))
        call = _last_msg_with(env.main_bot, texts.MYVAC_EMPTY[:20])
        assert "post:start" in _markup_datas(call)

    async def test_vacancies_empty_has_settings_cta(self, env, sessions):
        async with sessions() as s:
            await repo.set_candidate(s, UID, display_name="Анна",
                                     title="Dev", roles=["python"],
                                     levels=["middle"])
            await s.commit()
        await feed(env, upd(1, message=msg("/vacancies", UID)))
        call = _last_msg_with(env.main_bot, "Пока нет вакансий")
        assert "settings:open" in _markup_datas(call)

    async def test_liked_empty_has_feed_cta(self, env, sessions):
        await feed(env, upd(1, message=msg("/liked", UID)))
        call = _last_msg_with(env.main_bot, "ничего не лайкали")
        assert "vac:0" in _markup_datas(call)

    async def test_find_empty_has_feed_cta(self, env, sessions):
        async with sessions() as s:
            await repo.set_candidate(s, UID, display_name="Анна",
                                     title="Dev", roles=["python"],
                                     levels=["middle"])
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("find:start", UID)))
        await feed(env, upd(2, message=msg("ззззз несуществующее", UID)))
        call = _last_msg_with(env.main_bot, "ничего не нашлось")
        assert "vac:0" in _markup_datas(call)


class TestLikedListHeader:
    async def test_header_with_count(self, env, sessions):
        async with sessions() as s:
            for i in (1, 2):
                v = await repo.insert_parsed_vacancy(
                    s, make_pv(external_id=f"tg:h{i}"))
                await repo.decide_vacancy(s, v.id, True, 1)
            await repo.toggle_vacancy_like(s, UID, 1)
            await repo.toggle_vacancy_like(s, UID, 2)
            await s.commit()
        await feed(env, upd(1, message=msg("/liked", UID)))
        call = _last_msg_with(env.main_bot, "Понравившиеся вакансии</b>")
        assert call.text.startswith("❤️")
        assert "всего 2" in call.text


class TestLegacyReplyButton:
    async def test_old_magnifier_candidates_still_works(self, env, sessions):
        """Кнопка «🔎 Кандидаты» из кэша reply-клавиатуры (до v2.5) тоже
        открывает поиск — пользователь не упирается в молчание."""
        async with sessions() as s:
            await repo.upsert_user(s, UID, "u42", "Т")
            await repo.set_recruiter(s, UID, display_name="Anna",
                                     company="Acme", contact="@anna_hr")
            await s.commit()
        await feed(env, upd(1, message=msg("🔎 Кандидаты", UID)))
        # поиск кандидатов открыт: приглашение ввести ключевые слова
        assert any("Поиск кандидатов" in t
                   for t in tgmock.sent_texts(env.main_bot))
