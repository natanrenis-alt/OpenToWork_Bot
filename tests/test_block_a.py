"""Блок A: критические баги — визард, гейт, карточки, дайджест, рассылка, runner.

Каждый тест закрывает один пункт блока A (см. список исправлений).
"""
import asyncio
import contextlib
import logging
import time
from types import SimpleNamespace
from dataclasses import replace

import pytest
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import (
    EditMessageReplyMarkup, GetChatMember, GetMe, SendMessage, SendPhoto,
    SendVideo,
)
from aiogram.types import ChatMemberLeft, ChatMemberMember, ChatMemberOwner

from app import repo, texts
from app.distribution import broadcast_targets, run_digests, send_candidate_card
from app.gate import Gate
from app.handlers.admin import BcW
from app.runner import (
    PUMP_MAX_FAILS, _detach_routers, build_admin_dispatcher, build_dispatcher,
    pump_once, wait_services,
)
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, doc_msg, msg, photo_msg, upd
from tests.test_fanout import forbid_for
from tests.test_repo import make_pv

ABOUT = ("Опыт 4 года: ведение партнёров, аналитика, отчётность и командная работа "
         "ежедневно. Знала Python, SQL и Excel, готова к удалёнке и гибкому графику.")
ABOUT_LONG = "Веду партнёров, аналитика и отчётность. " + "Работала с CRM и рекламой. " * 120
ADMIN = 8111750343


def markup_datas(bot) -> set[str]:
    out = set()
    for kb in tgmock.sent_markups(bot):
        # v2.2 T5: быстрый старт шлёт и reply-клавиатуру меню — берём
        # callback-кнопки только с inline-клавиатур
        if not hasattr(kb, "inline_keyboard"):
            continue
        for row in kb.inline_keyboard:
            for b in row:
                if b.callback_data:
                    out.add(b.callback_data)
    for method in tgmock.calls_of(bot, SendPhoto) + tgmock.calls_of(bot, SendVideo):
        kb = method.reply_markup
        if kb and hasattr(kb, "inline_keyboard"):
            for row in kb.inline_keyboard:
                for b in row:
                    if b.callback_data:
                        out.add(b.callback_data)
    return out


async def run_candidate_wizard(env, uid=42, username="u42"):
    """Быстрый старт кандидата (v2.2 T5): согласие → роли → уровни.

    Останавливается перед выбором периодичности — тесты сами кликают
    fq:... (как раньше). Имя берётся из Telegram (first_name), шаги
    анкеты (должность, о себе, CV, ссылки, фото, страна) идут отдельно,
    кнопкой cand_extra:start — их тесты водят сами.
    """
    await feed(env, upd(1, callback_query=cbq("role:cand", uid, username=username)))
    await feed(env, upd(2, callback_query=cbq("cand_consent:yes", uid, username=username)))
    await feed(env, upd(13, callback_query=cbq("cr:python:0", uid, username=username)))
    await feed(env, upd(14, callback_query=cbq("crdone", uid, username=username)))
    await feed(env, upd(15, callback_query=cbq("lv:middle", uid, username=username)))
    await feed(env, upd(16, callback_query=cbq("lvdone", uid, username=username)))


async def start_cand_extra(env, uid=42, username="u42",
                           title="Python Developer", about=ABOUT):
    """v2.2 T5: быстрый старт + периодичность + вход в дополнение анкеты.

    Вводит должность и «о себе», останавливается на шаге CV (экран
    анкеты 3/6). title/about=None — пропустить шаг кнопкой."""
    await run_candidate_wizard(env, uid=uid, username=username)
    await feed(env, upd(17, callback_query=cbq("fq:instant", uid, username=username)))
    await feed(env, upd(18, callback_query=cbq("cand_extra:start", uid, username=username)))
    if title is not None:
        await feed(env, upd(19, message=msg(title, uid, 19, username)))
    else:
        await feed(env, upd(19, callback_query=cbq("skip:cand_title", uid, username=username)))
    if about is not None:
        await feed(env, upd(20, message=msg(about, uid, 20, username)))
    else:
        await feed(env, upd(20, callback_query=cbq("skip:cand_about", uid, username=username)))


async def run_cand_extra_full(env, uid=42, username="u42", cv=True):
    """v2.2 T5: полное дополнение анкеты до страны включительно:
    должность → «о себе» → CV (или пропуск) → ссылки (пропуск) →
    фото (пропуск) → страна «Россия». Профиль дописывается в финале."""
    await start_cand_extra(env, uid=uid, username=username)
    if cv:
        await feed(env, upd(21, message=doc_msg(uid, 21)))
    else:
        await feed(env, upd(21, callback_query=cbq(
            "skip:cand_cv", uid, username=username)))
    await feed(env, upd(22, callback_query=cbq(
        "skip:cand_links", uid, username=username)))
    await feed(env, upd(23, callback_query=cbq(
        "skip:cand_photo", uid, username=username)))
    await feed(env, upd(24, message=msg("Россия", uid, 24, username)))


# ---------------------------------------------------------------- A1


class TestFreqStep:
    async def test_freq_buttons_and_saves_only_after_pick(self, env):
        """v2.2 T5: быстрый старт — после уровней сразу периодичность
        (Шаг 3/3); профиль создаётся только после выбора fq:*, страна и
        остальные поля анкеты остаются пустыми (их заполнит cand_extra)."""
        await run_candidate_wizard(env)
        assert await get_state(env, 42) is not None  # CandW.freq
        # кнопки периодичности пришли в последнем сообщении
        assert {"fq:instant", "fq:daily", "fq:weekly"} <= markup_datas(env.main_bot)
        async with env.sessions() as s:
            assert await repo.get_candidate(s, 42) is None  # недозаполненная анкета не пишется
        await feed(env, upd(18, callback_query=cbq("fq:daily", 42)))
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            assert cand.frequency == "daily"
            assert cand.country == ""      # страна — в дополнении анкеты
            assert cand.title == ""
            assert cand.roles == ["python"]
            assert cand.levels == ["middle"]
            assert cand.display_name == "Тест"  # имя из Telegram (first_name)

    async def test_username_warning_before_freq_question(self, env):
        await run_candidate_wizard(env, username=None)
        texts_ = tgmock.sent_texts(env.main_bot)
        assert texts.CAND_NO_USERNAME in texts_
        # предупреждение строго ДО вопроса о периодичности
        assert texts_.index(texts.CAND_NO_USERNAME) < texts_.index(texts.CAND_FREQ)


# ---------------------------------------------------------------- A2


@pytest.fixture
async def gate_env(env):
    """Диспетчер с настоящим Gate (не подменённым) и мок-результатами API."""
    gate = Gate("ch", "chat", cache_sec=300, neg_cache_sec=10)
    _detach_routers()
    env.dp = build_dispatcher(env.ctx, gate)
    return env


def member_ok(bot, method):
    return ChatMemberMember(user=tgmock.tg_user(method.user_id))


def member_left(bot, method):
    return ChatMemberLeft(user=tgmock.tg_user(method.user_id))


async def _verify_answer(env, uid: int) -> str:
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey

    key = StorageKey(chat_id=uid, user_id=uid, bot_id=env.main_bot.id)
    fsm = FSMContext(storage=env.dp.storage, key=key)
    return str((await fsm.get_data())["va"])


class TestGateFlow:
    def _api_error(self, bot):
        """Мок: getChatMember падает TelegramAPIError (сбой Telegram API)."""
        bot.session.results[GetChatMember] = lambda b, m: (
            _ for _ in ()).throw(TelegramAPIError(method=m, message="boom"))

    async def test_new_user_start_shows_gate_not_math(self, gate_env):
        gate_env.main_bot.session.results[GetChatMember] = member_left
        await feed(gate_env, upd(1, message=msg("/start", 77)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert texts.WELCOME in joined
        assert texts.VERIFY_ASK not in joined
        assert "gate:check" in markup_datas(gate_env.main_bot)

    async def test_gate_check_after_subscribe_shows_menu(self, gate_env):
        """v2.2 T6: VERIFY_SCOPE=recruiter по умолчанию — «Проверить
        подписку» ведёт сразу в меню, пример не спрашиваем."""
        gate_env.main_bot.session.results[GetChatMember] = member_left
        await feed(gate_env, upd(1, message=msg("/start", 77)))
        # пользователь подписался — мок переключается на member
        gate_env.main_bot.session.results[GetChatMember] = member_ok
        await feed(gate_env, upd(2, callback_query=cbq("gate:check", 77)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert texts.GATE_OK in joined
        assert texts.ROLE_CHOICE in joined
        assert "Решите пример" not in joined

    async def test_api_error_message_shows_unavailable_not_fail(self, gate_env):
        """v1.4: сбой Telegram API на обычном сообщении — «проверка
        недоступна», а не «вы не подписаны» (подписанный не отсеян)."""
        self._api_error(gate_env.main_bot)
        await feed(gate_env, upd(1, message=msg("🔎 Вакансии", 77)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert texts.GATE_UNAVAILABLE in joined
        assert texts.GATE_FAIL not in joined
        assert texts.WELCOME not in joined

    async def test_api_error_start_shows_unavailable(self, gate_env):
        """/start при сбое API — тоже «проверка недоступна», без кнопок
        подписки (пользователь мог быть подписан давно)."""
        self._api_error(gate_env.main_bot)
        await feed(gate_env, upd(1, message=msg("/start", 77)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert texts.GATE_UNAVAILABLE in joined
        assert texts.WELCOME not in joined

    async def test_api_error_gate_check_button_no_false_accusation(self, gate_env):
        """Кнопка «Проверить подписку» при сбое API — алерт «не получилось
        проверить», а не «Ещё не подписаны»."""
        from aiogram.methods import AnswerCallbackQuery

        self._api_error(gate_env.main_bot)
        await feed(gate_env, upd(1, callback_query=cbq("gate:check", 77)))
        alerts = [c.text or "" for c in tgmock.calls_of(
            gate_env.main_bot, AnswerCallbackQuery)]
        assert any("Не получилось проверить подписку" in t for t in alerts)
        assert not any("Ещё не подписаны" in t for t in alerts)

    async def test_correct_answer_leads_to_role_choice(self, gate_env):
        """v2.2 T6: пример вызывает выбор рекрутерской роли; верный ответ
        возвращает к выбору роли."""
        gate_env.main_bot.session.results[GetChatMember] = member_ok
        await feed(gate_env, upd(1, callback_query=cbq("role:rec", 77)))
        assert "Решите пример" in "\n".join(tgmock.sent_texts(gate_env.main_bot))
        answer = await _verify_answer(gate_env, 77)
        await feed(gate_env, upd(2, message=msg(answer, 77)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert texts.VERIFY_OK in joined
        assert texts.ROLE_CHOICE in joined

    async def test_unsubscribed_callback_gets_gate_fail(self, gate_env):
        gate_env.main_bot.session.results[GetChatMember] = member_left
        await feed(gate_env, upd(1, callback_query=cbq("vac:0", 78)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert texts.GATE_FAIL in joined

    async def test_unverified_recruiter_event_gets_math(self, gate_env):
        """v2.2 T6: неверифицированный на рекрутерском действии получает
        пример; /help больше не спрашивает (не рекрутерское)."""
        gate_env.main_bot.session.results[GetChatMember] = member_ok
        await feed(gate_env, upd(1, message=msg("/help", 78)))
        assert "Решите пример" not in "\n".join(tgmock.sent_texts(gate_env.main_bot))
        await feed(gate_env, upd(2, message=msg("/favorites", 78)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert "Решите пример" in joined


# ---------------------------------------------------------------- T7.1 точный /start

class TestIsStartCommand:
    def test_variants(self):
        from app.handlers.common import is_start_command

        assert is_start_command(msg("/start")) is True
        assert is_start_command(msg("/start@hrvakslol_bot")) is True
        assert is_start_command(msg("/Start")) is True          # регистр
        assert is_start_command(msg("/start  с текстом")) is True  # первое слово
        assert is_start_command(msg("/startfoo")) is False       # ловушка T7.1
        assert is_start_command(msg("/startfoo@bot")) is False
        assert is_start_command(msg("привет /start")) is False
        assert is_start_command(photo_msg()) is False            # фото — не текст

    async def test_startfoo_goes_to_gate_not_primary_flow(self, gate_env):
        """T7.1: /startfoo — НЕ /start: неподписанный попадает в гейт,
        а не в первичный флоу (раньше startswith("/start") пускал его
        мимо гейта, где апдейт проваливался в никуда)."""
        gate_env.main_bot.session.results[GetChatMember] = member_left
        await feed(gate_env, upd(1, message=msg("/startfoo", 77)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert texts.GATE_FAIL in joined       # ушёл в гейт
        assert texts.WELCOME not in joined     # не первичный флоу

    async def test_start_and_start_bot_exact_match_primary_flow(self, gate_env):
        """T7.1: /start и /start@botname — валидные команды первичного флоу.
        (В мок-бота прописан getMe, чтобы CommandStart() матчил хвост;
        SimpleNamespace, т.к. мок User не имеет active_usernames.)"""
        gate_env.main_bot.session.results[GetMe] = SimpleNamespace(
            username="hrvakslol_bot", active_usernames=None)
        gate_env.main_bot.session.results[GetChatMember] = member_left
        await feed(gate_env, upd(1, message=msg("/start", 77)))
        await feed(gate_env, upd(2, message=msg("/start@hrvakslol_bot", 77)))
        joined = "\n".join(tgmock.sent_texts(gate_env.main_bot))
        assert joined.count(texts.WELCOME) == 2  # оба — первичный флоу
        assert texts.GATE_FAIL not in joined
        assert "Что-то пошло не так" not in joined


# ---------------------------------------------------------------- A3


def owner_ok(bot, method):
    return ChatMemberOwner(user=tgmock.tg_user(bot.id), is_anonymous=False)


class TestGateCache:
    def make_gate(self) -> Gate:
        return Gate("ch", "chat", cache_sec=300, neg_cache_sec=10)

    async def test_negative_cached_briefly(self):
        gate = self.make_gate()
        bot = tgmock.make_bot(results={GetChatMember: member_left})
        assert await gate.check(bot, 1) is False
        n = len(bot.session.calls)
        assert await gate.check(bot, 1) is False
        assert len(bot.session.calls) == n  # негатив из кэша, API не дёргаем

    async def test_negative_cache_expires_fast(self):
        gate = self.make_gate()
        bot = tgmock.make_bot(results={GetChatMember: member_left})
        await gate.check(bot, 1)
        assert len(bot.session.calls) == 1  # Left на канале — цикл прервался
        gate.neg_cache_sec = 0  # «прошло 10 секунд»
        await gate.check(bot, 1)
        assert len(bot.session.calls) == 2  # снова пошёл в API
        gate.neg_cache_sec = 10
        await gate.check(bot, 1)
        assert len(bot.session.calls) == 2  # свежий негатив снова из кэша

    async def test_positive_cached_long(self):
        gate = self.make_gate()
        bot = tgmock.make_bot(results={GetChatMember: member_ok})
        assert await gate.check(bot, 1) is True
        n = len(bot.session.calls)
        assert await gate.check(bot, 1) is True
        assert len(bot.session.calls) == n

    async def test_api_error_not_cached(self):
        gate = self.make_gate()
        bot = tgmock.make_bot(results={
            GetChatMember: lambda b, m: (_ for _ in ()).throw(
                TelegramAPIError(method=m, message="boom")),
        })
        # v1.4: «неизвестно», а не False — сбой API не объявляет
        # подписанного пользователя не-подписанным
        assert await gate.check(bot, 1) is None
        assert gate._cache == {}  # ошибка не закэширована
        bot.session.results[GetChatMember] = member_ok
        assert await gate.check(bot, 1) is True  # подписка видна сразу

    async def test_api_error_returns_last_negative(self):
        """Последняя ИЗВЕСТНАЯ запись — даже просроченная и даже негативная:
        это данные, а не приговор сбойного API."""
        gate = self.make_gate()
        gate._cache[1] = (time.monotonic() - 3600, False)  # старый негатив
        bot = tgmock.make_bot(results={
            GetChatMember: lambda b, m: (_ for _ in ()).throw(
                TelegramAPIError(method=m, message="boom")),
        })
        assert await gate.check(bot, 1) is False

    async def test_api_error_returns_last_positive(self):
        gate = self.make_gate()
        gate._cache[1] = (time.monotonic() - 3600, True)  # «старый» положительный
        bot = tgmock.make_bot(results={
            GetChatMember: lambda b, m: (_ for _ in ()).throw(
                TelegramAPIError(method=m, message="boom")),
        })
        assert await gate.check(bot, 1) is True

    async def test_invalidate_forces_recheck(self):
        gate = self.make_gate()
        bot = tgmock.make_bot(results={GetChatMember: member_left})
        await gate.check(bot, 1)
        n = len(bot.session.calls)
        gate.invalidate(1)
        await gate.check(bot, 1)
        assert len(bot.session.calls) > n

    async def test_self_check_flags_non_admin(self, caplog):
        gate = self.make_gate()
        bot_ok = tgmock.make_bot(results={GetChatMember: owner_ok})
        with caplog.at_level(logging.ERROR):
            await gate.self_check(bot_ok)
        assert not [r for r in caplog.records if r.levelno == logging.ERROR]

        bot_bad = tgmock.make_bot(results={GetChatMember: member_ok})
        with caplog.at_level(logging.ERROR):
            await gate.self_check(bot_bad)
        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors and "Бот должен быть админом" in errors[0]
        assert any("@ch" in m or "@chat" in m for m in errors)


# ---------------------------------------------------------------- A5


async def seed_cand(sessions, uid=42, **kw):
    async with sessions() as s:
        await repo.upsert_user(s, uid, "cand")
        base = dict(display_name="Анна", title="Dev", about=ABOUT,
                    roles=["python"], levels=["middle"], contact="@anna")
        base.update(kw)
        await repo.set_candidate(s, uid, **base)
        await s.commit()


class TestLongCaption:
    async def test_long_caption_splits_photo_and_text(self, env):
        await seed_cand(env.sessions, photo_file_id="ph", about=ABOUT_LONG)
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await send_candidate_card(env.ctx.bot, s, 42, cand, 42)
        photos = tgmock.calls_of(env.main_bot, SendPhoto)
        texts_ = tgmock.calls_of(env.main_bot, SendMessage)
        assert len(photos) == 1 and not photos[0].caption
        assert len(texts_) == 1 and "Анна" in texts_[0].text
        assert texts_[0].reply_markup is not None  # кнопки уехали с текстом

    async def test_short_caption_stays_on_photo(self, env):
        await seed_cand(env.sessions, photo_file_id="ph")
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await send_candidate_card(env.ctx.bot, s, 42, cand, 42)
        photos = tgmock.calls_of(env.main_bot, SendPhoto)
        assert len(photos) == 1 and photos[0].caption
        assert tgmock.calls_of(env.main_bot, SendMessage) == []

    async def test_video_only_gets_caption(self, env):
        await seed_cand(env.sessions, video_file_id="vid")
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await send_candidate_card(env.ctx.bot, s, 42, cand, 42)
        videos = tgmock.calls_of(env.main_bot, SendVideo)
        assert len(videos) == 1 and videos[0].caption

    async def test_photo_plus_video_adds_video_button(self, env):
        await seed_cand(env.sessions, photo_file_id="ph", video_file_id="vid")
        # vid: — хендлер для рекрутеров (блок B), даём 42 профиль рекрутера
        async with env.sessions() as s:
            await repo.set_recruiter(s, 42, display_name="Натан", contact="@n")
            await s.commit()
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await send_candidate_card(env.ctx.bot, s, 42, cand, 42)
        assert "vid:42" in markup_datas(env.main_bot)
        await feed(env, upd(1, callback_query=cbq("vid:42", 42)))
        assert tgmock.calls_of(env.main_bot, SendVideo)


# ---------------------------------------------------------------- A6


@pytest.fixture(autouse=True)
def _clean_pump_fails():
    from app.runner import _PUMP_FAILS
    _PUMP_FAILS.clear()
    yield
    _PUMP_FAILS.clear()


async def seed_pending(sessions) -> int:
    async with sessions() as s:
        v = await repo.insert_parsed_vacancy(s, make_pv(external_id="tg:a6/1"))
        await s.commit()
        return v.id


class TestModerationCard:
    async def test_moderation_card_never_overflows(self, sessions):
        from app.adminbot import render_moderation_card
        from app.cards import _visible_len
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(s, make_pv(external_id="tg:a6/big"))
            v.description = "Ищем сильного разработчика.\n\n" + "Требования: Python. " * 400
            v.url = "https://t.me/jobs/999"
            await s.commit()
            vid = v.id
        async with sessions() as s:
            v2 = await repo.get_vacancy(s, vid)
        card = await render_moderation_card(v2)
        assert _visible_len(card) <= 4096
        assert "Источник" in card

    def _boom(self, bot, method):
        raise RuntimeError("chat unavailable")

    async def test_pump_gives_up_after_five_fails(self, env):
        vid = await seed_pending(env.sessions)
        env.admin_bot.session.results[SendMessage] = self._boom
        for _ in range(PUMP_MAX_FAILS - 1):
            await pump_once(env.ctx)
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid)).pushed_at is None
        await pump_once(env.ctx)
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid)).pushed_at is not None
        # очередь освободилась — следующий проход ничего не подхватывает
        async with env.sessions() as s:
            assert await repo.pending_unpushed(s) == []

    async def test_pump_success_resets_counter(self, env):
        vid = await seed_pending(env.sessions)
        env.admin_bot.session.results[SendMessage] = self._boom
        await pump_once(env.ctx)
        await pump_once(env.ctx)
        env.admin_bot.session.results.clear()  # «починилось»
        await pump_once(env.ctx)
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid)).pushed_at is not None

    async def test_reject_shows_reasons_then_rejects(self, env):
        """C3.1: «Отклонить» сначала показывает причины; выбор причины
        отклоняет вакансию с rejection_note."""
        from app import repo as repo_mod

        vid = await seed_pending(env.sessions)
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mod:{vid}:no", ADMIN, message=msg("card", ADMIN))))
        # карточка ещё НЕ отклонена — вместо этого клавиатура причин
        async with env.sessions() as s:
            assert (await repo_mod.get_vacancy(s, vid)).status == "pending"
        edits = tgmock.calls_of(env.admin_bot, EditMessageReplyMarkup)
        assert edits and edits[-1].reply_markup is not None
        datas = [b.callback_data for row in
                 edits[-1].reply_markup.inline_keyboard for b in row]
        assert f"modr:{vid}:spam" in datas
        # выбор причины — отклонение с note
        await adp.feed_update(env.admin_bot, upd(
            2, callback_query=cbq(f"modr:{vid}:spam", ADMIN,
                                  message=msg("card", ADMIN))))
        async with env.sessions() as s:
            v = await repo_mod.get_vacancy(s, vid)
            assert v.status == "rejected"
            assert v.rejection_note == "Спам / реклама"
        statuses = [c.text for c in tgmock.calls_of(env.admin_bot, SendMessage)]
        assert any("Отклонено" in t for t in statuses)


# ---------------------------------------------------------------- A7


async def seed_digest_pair(sessions):
    """Два daily-кандидата и 3 одобренные вакансии."""
    async with sessions() as s:
        for uid in (42, 100):
            await repo.upsert_user(s, uid, f"u{uid}")
            await repo.set_candidate(s, uid, display_name="C", title="Dev",
                                     about="x", roles=["python"],
                                     levels=["senior"], frequency="daily")
        ids = []
        for i in range(3):
            v = await repo.insert_parsed_vacancy(s, make_pv(external_id=f"tg:a7/{i}"))
            await repo.decide_vacancy(s, v.id, True, 1)
            ids.append(v.id)
        await s.commit()
    return ids


class TestDigestIsolation:
    async def test_forbidden_one_user_does_not_break_others(self, env):
        ids = await seed_digest_pair(env.sessions)
        env.ctx.cfg = replace(env.ctx.cfg, digest_page_size=10, send_delay=0)
        env.main_bot.session.results[SendMessage] = forbid_for(100)
        await run_digests(env.ctx, weekly=False)
        async with env.sessions() as s:
            assert len(await repo.sent_ids(s, 42, ids)) == 3      # 42 — доставлен
            assert len(await repo.sent_ids(s, 100, ids)) == 0     # 100 — нет
            assert (await repo.get_user(s, 100)).blocked is True
            assert (await repo.get_user(s, 42)).blocked is False
            assert (await repo.get_candidate(s, 42)).last_digest_at is not None
            assert (await repo.get_candidate(s, 100)).last_digest_at is None

    async def test_send_error_keeps_window_open(self, env):
        ids = await seed_digest_pair(env.sessions)
        env.ctx.cfg = replace(env.ctx.cfg, digest_page_size=10, send_delay=0)
        env.main_bot.session.results[SendMessage] = lambda b, m: (_ for _ in ()).throw(
            TelegramBadRequest(method=m, message="Bad Request: test"))
        report = await run_digests(env.ctx, weekly=False)
        assert report["daily"] == 0
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).last_digest_at is None
            assert len(await repo.sent_ids(s, 42, ids)) == 0
            assert (await repo.get_user(s, 42)).blocked is False


# ---------------------------------------------------------------- A8


class TestBroadcastPrep:
    async def test_targets_exclude_blocked_and_banned(self, session):
        for uid in (1, 2, 3):
            await repo.upsert_user(session, uid, f"u{uid}")
        await repo.set_candidate(session, 1, display_name="A", title="T", about="x")
        await repo.set_candidate(session, 2, display_name="B", title="T", about="x")
        await repo.set_candidate(session, 3, display_name="C", title="T", about="x")
        await repo.mark_blocked(session, 2)
        await repo.set_banned(session, 3)
        assert await broadcast_targets(session, "cand") == [1]

    async def test_rec_targets_exclude_blocked(self, session):
        for uid in (1, 2):
            await repo.upsert_user(session, uid, f"u{uid}")
        await repo.set_recruiter(session, 1, display_name="R1", contact="@r1")
        await repo.set_recruiter(session, 2, display_name="R2", contact="@r2")
        await repo.mark_blocked(session, 2)
        assert await broadcast_targets(session, "rec") == [1]

    async def test_bc_text_invalid_html_stays_in_state(self, env):
        def bad_html(bot, method):
            if "oops" in (method.text or ""):
                raise TelegramBadRequest(method=method,
                                         message="Bad Request: can't parse entities")
            return bot.session._default(bot, method)

        env.main_bot.session.results[SendMessage] = bad_html
        await feed(env, upd(1, message=msg("/broadcast", ADMIN)))
        await feed(env, upd(2, message=msg("<b>oops</i> привет", ADMIN)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert "HTML невалиден" in joined
        assert await get_state(env, ADMIN) == BcW.text.state

    async def test_bc_text_valid_html_moves_to_confirm(self, env):
        await feed(env, upd(1, message=msg("/broadcast", ADMIN)))
        await feed(env, upd(2, message=msg("Привет, <b>друзья</b>!", ADMIN)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert texts.BROADCAST_CONFIRM.format(target="выбрать ниже") in joined
        assert await get_state(env, ADMIN) == BcW.confirm.state

    async def test_admin_format_messages_escaped(self, env):
        await feed(env, upd(1, message=msg("/del_channel", ADMIN)))
        await feed(env, upd(2, message=msg("/resolve", ADMIN)))
        await feed(env, upd(3, message=msg("/ban", ADMIN)))
        await feed(env, upd(4, message=msg("/unban", ADMIN)))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert "&lt;имя_канала&gt;" in joined
        assert "&lt;id репорта&gt;" in joined
        assert "&lt;telegram_id&gt;" in joined
        assert "<имя_канала>" not in joined


# ---------------------------------------------------------------- A9


class TestWatchdog:
    async def test_dead_service_task_asks_exit(self):
        stop = asyncio.Event()
        stop_task = asyncio.create_task(stop.wait())
        sleeper = asyncio.create_task(asyncio.sleep(30))

        async def die():
            raise RuntimeError("token revoked")

        try:
            exited = await wait_services([asyncio.create_task(die()), sleeper],
                                         stop_task)
            assert exited is True
        finally:
            stop_task.cancel()
            sleeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(stop_task, sleeper, return_exceptions=True)

    async def test_stop_event_means_clean_shutdown(self):
        stop = asyncio.Event()
        stop_task = asyncio.create_task(stop.wait())
        sleeper = asyncio.create_task(asyncio.sleep(30))
        stop.set()
        try:
            exited = await wait_services([sleeper], stop_task)
            assert exited is False
        finally:
            sleeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(sleeper, return_exceptions=True)
