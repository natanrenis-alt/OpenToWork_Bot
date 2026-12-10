"""v2.0 T1: устаревшие колбэки — сообщение старше 48 часов (InaccessibleMessage).

Основной бот: алерт «Это сообщение устарело. Открою меню заново.» + новое
сообщение с меню и reply-клавиатурой главного меню; хендлер не вызывается.
Предложка: тот же алерт, но вместо меню — «карточка уже недоступна,
дождитесь следующей», без клавиатуры; решение по вакансии не принимается.
Свежие колбэки и обычные сообщения проходят как раньше.
"""
from __future__ import annotations

from aiogram.methods import AnswerCallbackQuery, SendMessage
from aiogram.types import CallbackQuery, Chat, InaccessibleMessage, Update

from app import repo, texts
from app.runner import _detach_routers, build_admin_dispatcher
from tests import tgmock

ADMIN = 8111750343


def stale_cbq(data: str, uid: int = 42) -> CallbackQuery:
    """v2.0 T1: колбэк по сообщению старше 48 часов — date=0 (эпоха)."""
    return CallbackQuery(
        id=f"cb{uid}", from_user=tgmock.tg_user(uid), chat_instance="ci",
        data=data,
        message=InaccessibleMessage(
            chat=Chat(id=uid, type="private"), message_id=1, date=0))


class TestStaleMainBot:
    async def test_stale_callback_intercepted(self, env):
        """v2.0 T1: устаревший колбэк основного бота — алерт с show_alert
        и одно сообщение с меню; хендлер и гейт не запускаются."""
        await env.dp.feed_update(env.main_bot, Update(
            update_id=1, callback_query=stale_cbq("gate:check")))
        answers = tgmock.calls_of(env.main_bot, AnswerCallbackQuery)
        assert len(answers) == 1
        assert answers[0].show_alert is True
        assert answers[0].text == texts.STALE_CALLBACK
        # ровно одно сообщение — меню заново; ни GATE_OK, ни меню-хендлера
        assert tgmock.sent_texts(env.main_bot) == [texts.STALE_CALLBACK_MENU]
        # сообщение несёт reply-клавиатуру главного меню (как show_main_menu)
        sent = [c for c in env.main_bot.session.calls
                if isinstance(c, SendMessage)]
        assert sent and sent[0].reply_markup is not None
        assert sent[0].reply_markup.keyboard

    async def test_fresh_callback_passes(self, env):
        """v2.0 T1: свежий колбэк (обычное Message) доходит до хендлера."""
        await env.dp.feed_update(env.main_bot, Update(
            update_id=2,
            callback_query=tgmock.cbq(
                "gate:check", message=tgmock.msg(".", 42))))
        assert texts.GATE_OK in tgmock.sent_texts(env.main_bot)

    async def test_plain_message_passes(self, env):
        """v2.0 T1: обычное сообщение проходит middleware без помех."""
        await env.dp.feed_update(env.main_bot, Update(
            update_id=3, message=tgmock.msg("/menu", 42)))
        assert texts.ROLE_CHOICE in tgmock.sent_texts(env.main_bot)


class TestStaleAdminBot:
    async def test_stale_callback_no_decision(self, env, sessions):
        """v2.0 T1: устаревший колбэк предложки — алерт и «дождитесь
        следующей» без клавиатуры; вакансия не решается (хендлер не вызван)."""
        from app.textparse import parse_vacancy_text

        pv = parse_vacancy_text(
            "Senior Python Developer\nУдалённо, 3000-5000$. Писать: @hr_t1",
            source="channel:t1", external_id="tg:t1/9")
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(s, pv)
            await s.commit()
            vid = v.id
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, Update(
            update_id=4, callback_query=stale_cbq(f"mod:{vid}:ok", uid=ADMIN)))
        answers = tgmock.calls_of(env.admin_bot, AnswerCallbackQuery)
        assert len(answers) == 1
        assert answers[0].show_alert is True
        assert answers[0].text == texts.STALE_CALLBACK
        # вместо меню — «карточка уже недоступна», без клавиатуры
        assert tgmock.sent_texts(env.admin_bot) == [texts.STALE_CALLBACK_ADMIN]
        sent = [c for c in env.admin_bot.session.calls
                if isinstance(c, SendMessage)]
        assert sent and sent[0].reply_markup is None
        # решение по вакансии не принято
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "pending"
            assert v.decided_by is None
