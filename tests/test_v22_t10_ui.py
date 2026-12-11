"""v2.2 T10: интерфейс — максимально просто для новичков и красиво.

Главное меню несёт inline-кнопки всех разделов (main_menu_kb) вместе
с постоянной reply-панелью 2×2 (панель — sendMessage, кнопки разделов —
edit_reply_markup, обе живы одновременно); тексты меню — без перечисления
команд (команды остались в /help шорткатами); настройки — парными рядами
с заголовком-подсказкой; лента вакансий открывается заголовком «сколько
всего» перед карточками.
"""
from __future__ import annotations

from datetime import timedelta

from aiogram.methods import EditMessageReplyMarkup, EditMessageText, SendMessage

from app import repo, texts
from app.keyboards import menu_reply_kb, settings_kb
from app.models import utcnow
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

UID = 42


def _inline_rows(kb) -> list[list[str]]:
    return [[b.callback_data for b in row] for row in kb.inline_keyboard]


def _edit_markup_datas(env) -> list[str]:
    """callback_data всех кнопок, прикреплённых edit_reply_markup."""
    datas: list[str] = []
    for call in tgmock.calls_of(env.main_bot, EditMessageReplyMarkup):
        if call.reply_markup:
            datas += [b.callback_data
                      for row in call.reply_markup.inline_keyboard
                      for b in row]
    return datas


def _last_reply_kb(env):
    kbs = [c.reply_markup for c in tgmock.calls_of(env.main_bot, SendMessage)
           if c.reply_markup and hasattr(c.reply_markup, "keyboard")]
    return kbs[-1] if kbs else None


async def _seed_candidate(sessions):
    async with sessions() as s:
        await repo.upsert_user(s, UID, "u42")
        await repo.set_candidate(s, UID, display_name="C", title="Python Dev",
                                 about="x", roles=["python"],
                                 levels=["senior"])
        await s.commit()


class TestMainMenuInlineButtons:
    """/start с профилем: текст меню + reply-панель + inline-разделы."""

    async def test_start_attaches_inline_sections(self, env, sessions):
        await _seed_candidate(sessions)
        await feed(env, upd(1, message=msg("/start", UID)))
        datas = _edit_markup_datas(env)
        assert datas, "inline-кнопки разделов не прикреплены к меню"
        for cb_data in ("vac:0", "find:start", "lkd:0",
                        "profile:view", "settings:open", "role:switch"):
            assert cb_data in datas, cb_data
        # рекрутерских разделов у чистого кандидата нет
        assert "post:start" not in datas

    async def test_reply_panel_2x2(self, env, sessions):
        await _seed_candidate(sessions)
        await feed(env, upd(1, message=msg("/start", UID)))
        kb = _last_reply_kb(env)
        assert kb is not None, "reply-панель не установлена"
        rows = [[b.text for b in row] for row in kb.keyboard]
        assert rows == [["🔎 Вакансии", "👤 Профиль"],
                        ["⚙️ Настройки", "☰ Меню"]]

    async def test_recruiter_menu_sections_and_panel(self, env, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, UID, "u42")
            await repo.set_recruiter(s, UID, display_name="R",
                                     contact="@r_hr")
            await s.commit()
        await feed(env, upd(1, message=msg("/start", UID)))
        datas = _edit_markup_datas(env)
        for cb_data in ("post:start", "search:start", "fav:0", "myvac:open"):
            assert cb_data in datas, cb_data
        assert "vac:0" not in datas  # профиля кандидата нет
        kb = _last_reply_kb(env)
        flat = [b.text for row in kb.keyboard for b in row]
        assert flat == ["🔎 Вакансии", "👤 Профиль",
                        "⚙️ Настройки", "☰ Меню",
                        "📋 Разместить", "🔎 Кандидаты"]

    async def test_menu_main_callback_edits_in_place(self, env, sessions):
        """menu:main редактирует сообщение меню, кнопки разделов остаются."""
        await _seed_candidate(sessions)
        await feed(env, upd(1, message=msg("/start", UID)))
        await feed(env, upd(2, callback_query=cbq("menu:main", UID)))
        edits = [c for c in tgmock.calls_of(env.main_bot, EditMessageText)
                 if c.reply_markup]
        assert edits, "меню не отредактировалось с клавиатурой"
        last = edits[-1].reply_markup
        datas = [b.callback_data for row in last.inline_keyboard for b in row]
        assert "vac:0" in datas
        assert "settings:open" in datas


class TestMenuTextsForNovices:
    """Тексты меню — кнопки вместо команд; /help вводит в курс дела."""

    def test_menu_texts_have_no_commands(self):
        commands = ("/vacancies", "/profile", "/settings", "/post",
                    "/search", "/favorites", "/myvacancies")
        for t in (texts.MENU_CANDIDATE, texts.MENU_RECRUITER,
                  texts.MENU_ADMIN):
            for cmd in commands:
                assert cmd not in t, (cmd, t)

    def test_menu_texts_explain_buttons(self):
        assert "Вакансии за неделю" in texts.MENU_CANDIDATE
        assert "Поиск вакансий" in texts.MENU_CANDIDATE
        assert "Разместить вакансию" in texts.MENU_RECRUITER
        assert "Поиск кандидатов" in texts.MENU_RECRUITER

    def test_help_buttons_first_commands_kept(self):
        assert "кнопками" in texts.HELP
        assert "/start" in texts.HELP      # шорткаты остались
        assert "/vacancies" in texts.HELP

    async def test_help_shows_intro(self, env):
        await feed(env, upd(1, message=msg("/help", UID)))
        assert any(texts.HELP == t for t in tgmock.sent_texts(env.main_bot))


class TestSettingsCompact:
    """Настройки: парные ряды и заголовок-подсказка."""

    def test_kb_pairs_rows(self):
        rows = _inline_rows(settings_kb(has_cand=True, has_rec=False))
        assert ["settings:roles", "settings:freq"] in rows
        assert ["wantall:toggle", "salary:toggle"] in rows
        assert any(row[:2] == ["settings:fmt", "geo:toggle"]
                   for row in rows)
        assert ["vis:toggle"] in rows
        assert ["deact:cand"] in rows
        assert ["ss:list", "role:switch"] in rows
        assert rows[-1] == ["menu:main"]

    def test_kb_toggle_labels_show_state(self):
        on = settings_kb(has_cand=True, has_rec=False, want_all=True,
                         only_with_salary=True)
        off = settings_kb(has_cand=True, has_rec=False)
        on_texts = [b.text for row in on.inline_keyboard for b in row]
        off_texts = [b.text for row in off.inline_keyboard for b in row]
        assert "🌐 Все вакансии: ВКЛ" in on_texts
        assert "🌐 Все вакансии: ВЫКЛ" in off_texts
        assert "💵 Только с зарплатой: ВКЛ" in on_texts
        assert "💵 Только с зарплатой: ВЫКЛ" in off_texts

    async def test_settings_screen_header_and_geo(self, env, sessions):
        await _seed_candidate(sessions)
        await feed(env, upd(1, message=msg("⚙️ Настройки", UID)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert texts.SETTINGS in joined
        assert "📍 Гео: любая страна" in joined
        rows = _inline_rows(tgmock.sent_markups(env.main_bot)[-1])
        assert ["settings:roles", "settings:freq"] in rows

    def test_reply_kb_shape_unit(self):
        kb = menu_reply_kb(has_rec=False)
        assert [[b.text for b in row] for row in kb.keyboard] == [
            ["🔎 Вакансии", "👤 Профиль"],
            ["⚙️ Настройки", "☰ Меню"],
        ]
        kb_rec = menu_reply_kb(has_rec=True)
        assert len(kb_rec.keyboard) == 3


class TestFeedHeader:
    """Лента «Вакансии за неделю» открывается заголовком с числом."""

    async def test_first_page_gets_header(self, env, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, UID, "u42")
            await repo.set_candidate(s, UID, display_name="C",
                                     title="Dev", about="x",
                                     roles=["python"], levels=["senior"])
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:th/1"))
            await repo.decide_vacancy(s, v.id, True, 1)
            v.approved_at = utcnow() - timedelta(seconds=2)
            await s.commit()
        await feed(env, upd(1, message=msg("🔎 Вакансии", UID)))
        sent = tgmock.sent_texts(env.main_bot)
        header = texts.FEED_HEADER.format(total=1)
        assert header in sent
        # заголовок — до первой карточки
        card_idx = next(i for i, t in enumerate(sent) if "tg:th/1" in t)
        assert sent.index(header) < card_idx

    async def test_empty_feed_no_header(self, env, sessions):
        await _seed_candidate(sessions)
        await feed(env, upd(1, message=msg("🔎 Вакансии", UID)))
        sent = tgmock.sent_texts(env.main_bot)
        assert texts.FEED_HEADER.format(total=0) not in sent
        assert texts.NO_VACANCIES in sent
