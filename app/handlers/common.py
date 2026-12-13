"""Общий контур: доступ (гейт+верификация), /start, меню, профиль, настройки.

Middleware открывает сессию БД на каждое событие и держит порядок доступа:
админ → сразу всё; обычный пользователь → подписка на канал+чат →
верификация «человек ли» → функциональность.
"""
from __future__ import annotations

import logging

from aiogram import F, Router, html
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery, ChatMemberUpdated, InaccessibleMessage, Message,
)

from app import repo, texts
from app.distribution import Ctx, send_candidate_card
from app.fsm_storage import bind_session, unbind_session
from app.gate import Gate
from app.group_sources import handle_group_edit, ingest_group_message
from app.handlers import filters
from app.keyboards import (
    cand_formats_kb, consent_kb, confirm_delete_kb, freq_kb, gate_kb,
    levels_kb, main_menu_kb, menu_reply_kb, profile_edit_kb, roles_kb,
    role_choice_kb, settings_kb, verify_retry_kb,
)
from app.parsing import normalize_tg_contact
from app.roles import FORMAT_TITLES as _FORMAT_TITLES
from app.verification import COOLDOWN_SEC, MAX_ATTEMPTS, MathTask, check_answer, make_task

log = logging.getLogger("otw.common")

router = Router(name="common")


class Verify(StatesGroup):
    waiting_answer = State()


class CandEdit(StatesGroup):
    """Редактирование одного поля профиля кандидата (B1.3)."""
    value = State()


class RecEdit(StatesGroup):
    """Редактирование одного поля профиля рекрутера (B1.3)."""
    value = State()


def lock_minutes(left: int) -> int:
    """Осталось ждать N минут (минимум 1 — пока блокировка не кончилась)."""
    return max(1, (left + 59) // 60)


# v2.2 T6: рекрутерские действия — только перед ними спрашивается пример
# «человек ли ты» при VERIFY_SCOPE=recruiter (кандидатский онбординг не
# пугаем: рекрутеров всё равно модерирует админ). Префиксы колбэков —
# обработчики app/handlers/recruiter.py (F.data в том файле);
# role:rec/role:both живут в common.py и перечислены явно.
RECRUITER_CB_PREFIXES: tuple[str, ...] = (
    "post:start", "search:start",            # вход в визарды публикации/поиска
    "skip:rec_", "skip:vac_",                 # пропуски шагов визардов рекрутера
    "vmode:",                                  # выбор режима вакансии (текст/шаги)
    "appl:",                                   # решения по откликам
    "cv:", "vid:",                            # выгрузка CV/видео кандидатов
    "ext:",                                    # продление вакансии
    "fav:",                                    # избранное рекрутера
    "liker:",                                  # лайки анкет
    "myvac:",                                  # мои вакансии
    "report:r:", "repr:",                     # репорты на анкеты
    "sf:", "sfl:", "sfr:", "spg:",           # фильтры/пагинация поиска кандидатов
    "vfm:", "vlv:",                           # просмотр кандидата из выдачи
)
# команды рекрутера и кнопки постоянной reply-клавиатуры
RECRUITER_COMMANDS = frozenset(("/post", "/search", "/favorites",
                                "/myvacancies"))
# v2.5: «🔍 Кандидаты» — новый текст кнопки; «🔎 Кандидаты» — legacy-алиас
# из кэша reply-клавиатуры (обновляется при следующем открытии меню)
RECRUITER_REPLY_BUTTONS = frozenset(("📋 Разместить", "🔍 Кандидаты",
                                     "🔎 Кандидаты"))
# FSM-группы рекрутера (app/handlers/recruiter.py): состояние вида
# "RecW:name" — проверяем по префиксу имени группы
RECRUITER_STATE_PREFIXES = ("RecW", "VacW", "Search")


def _first_word(text: str) -> str:
    """Первое слово сообщения в нижнем регистре без @bot-хвоста."""
    return (text or "").strip().split(maxsplit=1)[0].split("@")[0].lower() \
        if (text or "").strip() else ""


def is_recruiter_action(event, state: str | None) -> bool:
    """v2.2 T6: событие — рекрутерское действие?

    Колбэки role:rec/role:both, префиксы обработчиков recruiter.py,
    команды /post /search /favorites /myvacancies, reply-кнопки
    «📋 Разместить»/«🔍 Кандидаты» и FSM-состояния групп рекрутера."""
    if isinstance(event, CallbackQuery):
        data = event.data or ""
        return (data in ("role:rec", "role:both")
                or data.startswith(RECRUITER_CB_PREFIXES))
    if isinstance(event, Message):
        if event.text in RECRUITER_REPLY_BUTTONS:
            return True
        if _first_word(event.text or "") in RECRUITER_COMMANDS:
            return True
    # сообщение внутри визарда/состояния рекрутера (RecW/VacW/Search)
    if state:
        return state.startswith(RECRUITER_STATE_PREFIXES)
    return False


def is_start_command(event) -> bool:
    """Точное совпадение команды /start (T7.1).

    Раньше `(event.text or "").startswith("/start")` пропускал в первичный
    флоу и всё, что начинается с /start: /startfoo обходил гейт и
    верификацию, потому что CommandStart() у cmd_start его не матчит
    (точно /start), — апдейт просто проваливался в никуда, а гейт был
    уже пройден. Теперь: первое слово, без бота-хвоста (/start@botname
    валиден), в нижнем регистре, пустой текст (фото/файл) — не /start.
    """
    if not isinstance(event, Message):
        return False
    text = (event.text or "").strip()
    if not text:
        return False
    return text.split(maxsplit=1)[0].split("@")[0].lower() == "/start"


async def safe_edit(cb: CallbackQuery, text: str, reply_markup=None):
    """Отредактировать экран навигации на месте (F1.2).

    Экраны меню/настроек/админки раньше каждый раз сыпали НОВОЕ сообщение —
    теперь редактируются. Если сообщение нельзя отредактировать (старое,
    удалено, «not modified») — fallback на новое сообщение.
    """
    from aiogram.exceptions import TelegramBadRequest

    try:
        return await cb.message.edit_text(
            text, reply_markup=reply_markup, parse_mode="HTML",
            disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if ("message is not modified" in str(e)
                or "message can't be edited" in str(e).lower()):
            return await cb.message.answer(text, reply_markup=reply_markup)
        raise


# ---------------------------------------------------------------- middleware


async def access_middleware(handler, event, data):
    """Гейт подписки + верификация + сессия БД на каждое событие.

    Админы (ADMIN_IDS) проходят без гейта и верификации — god mode.
    Апдейт фиксируется отдельным коммитом сразу после upsert: дальше
    FSM-операции едут в транзакции апдейта (DbStorage), и ранние выходы
    не должны затирать их откатом (SQLite не пишет из двух соединений).
    """
    ctx: Ctx = data["ctx"]
    gate: Gate = data["gate"]
    tg_user = data.get("event_from_user")
    if tg_user is None or tg_user.is_bot:
        return
    chat = getattr(event, "chat", None)
    if chat is not None and chat.type != "private":
        return  # работаем только в личке с ботом

    is_admin = ctx.cfg.is_admin(tg_user.id)
    async with ctx.sessions() as session:
        dbuser = await repo.upsert_user(
            session, tg_user.id, tg_user.username or "", tg_user.first_name or "",
            is_admin=is_admin)
        # P0-4: blocked сбрасывается в upsert_user (раз апдейт пришёл — бот
        # снова доступен). banned — настоящий бан админом, блокирует намертво.
        if dbuser.banned and not is_admin:
            return
        await session.commit()  # upsert отдельно от работы хендлера

        text_event = event if isinstance(event, Message) else event.message
        state: FSMContext | None = data.get("state")
        token = bind_session(session)
        try:
            async def _ask_verify() -> None:
                # кулдаун: после исчерпания попыток новых примеров не даём
                left = repo.verify_lock_left(dbuser)
                if left > 0:
                    await text_event.answer(texts.VERIFY_LOCKED.format(
                        minutes=lock_minutes(left)))
                    return
                task = make_task()
                if state:
                    await state.set_state(Verify.waiting_answer)
                    await state.update_data(
                        vq=task.question, va=task.answer, attempts=MAX_ATTEMPTS)
                await text_event.answer(texts.VERIFY_ASK.format(question=task.question))

            if not is_admin:
                # 1) первичный флоу (/start и «Проверить подписку») идёт мимо
                # гейта и верификации — cmd_start/gate_check сами показывают
                # приветствие или задают пример (раньше они были недостижимы)
                is_start = is_start_command(event)
                is_gate_cb = (isinstance(event, CallbackQuery)
                              and event.data == "gate:check")
                if not (is_start or is_gate_cb):
                    # гейт подписки; None = Telegram API недоступен и нет
                    # кэша — честно просим повторить, а не «вы не подписаны»
                    subscribed = await gate.check(ctx.bot, tg_user.id)
                    if subscribed is None:
                        if isinstance(event, CallbackQuery):
                            await event.answer()
                        await text_event.answer(texts.GATE_UNAVAILABLE)
                        return
                    if not subscribed:
                        if isinstance(event, CallbackQuery):
                            await event.answer()
                        await text_event.answer(texts.GATE_FAIL, reply_markup=gate_kb(
                            ctx.cfg.gate_channel, ctx.cfg.gate_chat))
                        return
                    # 2) верификация «человек». A4: раньше неверифицированный
                    # пользователь в состоянии waiting_answer проходил дальше
                    # по любым CallbackQuery (проверка была только у Message
                    # с «/») — кнопки визардов открывались без верификации.
                    current = await state.get_state() if state else None
                    # v1.9 T5: VERIFY_ENABLED=false — пример не спрашиваем.
                    # v2.2 T6: VERIFY_SCOPE=recruiter — пример только перед
                    # рекрутерскими действиями (кандидатский онбординг
                    # проходит без него); all — как раньше, у всех
                    if ctx.cfg.verify_enabled and not dbuser.verified_at:
                        needs_verify = (
                            ctx.cfg.verify_scope == "all"
                            or is_recruiter_action(event, current))
                        if needs_verify:
                            if isinstance(event, CallbackQuery):
                                if (event.data or "") not in ("gate:check",
                                                               "verify:retry"):
                                    # сценарий продолжится после верного
                                    # ответа: выбор роли покажем заново
                                    if (event.data or "") in ("role:rec",
                                                               "role:both") \
                                            and state:
                                        await state.update_data(
                                            verify_next="role_pick")
                                    await _ask_verify()
                                    await session.commit()  # FSM-запись переживает выход
                                    return
                            else:
                                if current != Verify.waiting_answer:
                                    await _ask_verify()
                                    await session.commit()
                                    return
                                # команды посреди верификации не уводят из
                                # проверки (кроме /start, который сам
                                # разрулит первичный флоу; точное совпадение
                                # — T7.1: /startfoo это просто команда, она
                                # возвращает к примеру)
                                if (current == Verify.waiting_answer
                                        and isinstance(event, Message)
                                        and (event.text or "").startswith("/")
                                        and not is_start_command(event)):
                                    await _ask_verify()
                                    await session.commit()
                                    return

            data["dbuser"] = dbuser
            data["session"] = session
            try:
                await handler(event, data)
                await session.commit()
            except Exception:
                await session.rollback()
                raise
        finally:
            unbind_session(token)


# группы-источники (чаты, бот-участник) ------------------------------------


def _group_source_name(event, cfg) -> str:
    """Имя чата-источника или "": event из супергруппы из GROUP_SOURCES?"""
    chat = getattr(event, "chat", None)
    if chat is None or (getattr(chat, "type", "") or "") not in ("group", "supergroup"):
        return ""
    uname = (getattr(chat, "username", "") or "").strip().lower()
    return uname if uname in cfg.group_sources else ""


async def group_source_middleware(handler, event, data):
    """Новые сообщения чатов-источников (GROUP_SOURCES) → вакансии.

    Регистрируется ДО access_middleware: чат-источник не проходит гейт и
    верификацию (автор поста — не наш пользователь), а пользовательские
    хендлеры работают только в личке. Сообщение уходит в общий конвейер
    каналов (app/group_sources): русский язык + удалёнка + антискам +
    дедуп + модерация/автодоверие. НИКОГДА не отвечает в чате и не
    бросает исключений (иначе errors_handler ответил бы в чат на 44k
    участников): сбой — лог + троттлированный алерт админу (F4).
    """
    ctx: Ctx = data["ctx"]
    cfg = ctx.cfg
    if not cfg.group_sources:
        return await handler(event, data)
    name = _group_source_name(event, cfg)
    if not name or not isinstance(event, Message):
        return await handler(event, data)
    if not (event.message_id or 0):
        return  # служебное — не парсим и в чат не идём
    text = event.text or event.caption or ""
    try:
        async with ctx.sessions() as s:
            # v1.5-семантика: блок-лист имён каналов — чтобы промо-футеры
            # «пост из @canala» не стали контактом рекрутера
            channels = await repo.list_channels(s)
            channel_names = frozenset(ch.name.lower() for ch in channels)
            status = await ingest_group_message(
                s, cfg, name, event.message_id, text, event.date,
                channel_names)
            await s.commit()
        if status == "inserted":
            log.info("Чат-источник @%s: сообщение %d — вакансия в очередь "
                     "модерации", name, event.message_id)
        elif status == "error":
            from app import obs

            await obs.alert_admin(
                ctx.admin_bot, ctx.cfg.admin_chat_id, "чат-источник",
                detail=f"@{name} сообщение {event.message_id} не обработано")
    except Exception as e:  # noqa: BLE001 — поллинг не должен падать от чата
        log.exception("Чат-источник @%s: сообщение %d не обработано",
                      name, event.message_id)
        from app import obs

        await obs.alert_admin(
            ctx.admin_bot, ctx.cfg.admin_chat_id, "чат-источник",
            detail=f"@{name} сообщение {event.message_id}",
            tail=obs.traceback_tail(e))
    return  # сообщение чата не идёт дальше по цепочке


async def group_source_edit_middleware(handler, event, data):
    """Правки сообщений чатов-источников: автор переписал пост на
    «вакансия закрыта» — закрываем одобренную вакансию (F3). Молча."""
    ctx: Ctx = data["ctx"]
    cfg = ctx.cfg
    if not cfg.group_sources:
        return await handler(event, data)
    name = _group_source_name(event, cfg)
    if not name or not isinstance(event, Message):
        return await handler(event, data)
    if not (event.message_id or 0):
        return
    try:
        async with ctx.sessions() as s:
            await handle_group_edit(
                s, name, event.message_id, event.text or event.caption or "")
            await s.commit()
    except Exception:  # noqa: BLE001
        log.exception("Чат-источник @%s: правка %d не обработана",
                      name, event.message_id)
    return


# v2.0 T1: устаревшие колбэки (сообщение старше 48 часов) ------------------


def _is_stale_cb(event: CallbackQuery) -> bool:
    """v2.0 T1: колбэк по сообщению, которое Telegram уже не отдаёт:
    InaccessibleMessage (старше 48 ч) или сообщения нет вовсе. Редактировать
    и отвечать на месте в нём нельзя — любые edit-хендлеры обречены."""
    return event.message is None or isinstance(event.message, InaccessibleMessage)


async def _answer_stale_cb(event: CallbackQuery) -> None:
    """v2.0 T1: всплывающий алерт «сообщение устарело»; сбой не роняет апдейт."""
    try:
        await event.answer(texts.STALE_CALLBACK, show_alert=True)
    except Exception as e:  # noqa: BLE001 — устаревший колбэк не должен падать
        log.warning("v2.0 T1: алерт на устаревший колбэк не ушёл: %s", e)


async def stale_callback_middleware(handler, event: CallbackQuery, data):
    """v2.0 T1: внешний перехват устаревших колбэков основного бота.

    Через 48 часов Telegram делает сообщение InaccessibleMessage: edit-кнопки
    на нём падают, а хендлеры продолжают пробовать. Теперь: алерт «Это
    сообщение устарело» + новое сообщение с меню (reply-клавиатура — та же
    функция, что в show_main_menu); хендлер НЕ вызывается. Регламент
    порядка (спека T1): на callback_query ПОСЛЕ throttle (v1.4 T3) и
    ДО access_middleware — отвечает до гейта/верификации, без сессии БД."""
    if _is_stale_cb(event):
        await _answer_stale_cb(event)
        bot = data.get("bot")
        if bot is not None:
            try:
                await bot.send_message(
                    event.from_user.id, texts.STALE_CALLBACK_MENU,
                    reply_markup=menu_reply_kb(False))
            except Exception as e:  # noqa: BLE001
                log.warning("v2.0 T1: меню на устаревший колбэк не ушло: %s", e)
        return  # без вызова обработчика
    return await handler(event, data)


async def admin_stale_callback_middleware(handler, event: CallbackQuery, data):
    """v2.0 T1: вариант для бота предложки. Карточки модерации приходят
    в чат предложки и недоступны навсегда: вместо меню — текст «дождитесь
    следующей», без клавиатуры; хендлер не вызывается."""
    if _is_stale_cb(event):
        await _answer_stale_cb(event)
        bot = data.get("bot")
        if bot is not None:
            try:
                await bot.send_message(
                    event.from_user.id, texts.STALE_CALLBACK_ADMIN)
            except Exception as e:  # noqa: BLE001
                log.warning("v2.0 T1: ответ предложки не ушёл: %s", e)
        return  # без вызова обработчика
    return await handler(event, data)


@router.my_chat_member()
async def on_my_chat_member(event: ChatMemberUpdated, ctx: Ctx):
    """Пользователь заблокировал/разблокировал бота (P0-4).

    Обновления my_chat_member идут мимо access_middleware — сессию открываем
    сами. kicked/left → blocked (не тратим попытки доставки), снова member →
    разблокирован.
    """
    status = event.new_chat_member.status
    if status in ("kicked", "left"):
        blocked = True
    elif status in ("member", "administrator", "creator"):
        blocked = False
    else:
        return
    async with ctx.sessions() as s:
        await repo.mark_blocked(s, event.from_user.id, blocked)
        await s.commit()


# ---------------------------------------------------------------- /start и меню


@router.message(CommandStart())
async def cmd_start(m: Message, state: FSMContext, ctx: Ctx, gate: Gate,
                   dbuser, session):
    """Первичный флоу: подписка → верификация → меню.

    Сюда попадают и не подписанные (middleware пропускает /start) — поэтому
    гейт проверяется самим хендлером: отписался — снова приветствие с кнопками.
    """
    await state.clear()
    if not dbuser.is_admin:
        subscribed = await gate.check(ctx.bot, m.from_user.id)
        if subscribed is None:
            # v1.4: сбой Telegram API — не «вы не подписаны», а «проверка
            # недоступна»; подписанный пользователь попробует ещё раз
            await m.answer(texts.GATE_UNAVAILABLE)
            return
        if not subscribed:
            await m.answer(texts.WELCOME, reply_markup=gate_kb(
                ctx.cfg.gate_channel, ctx.cfg.gate_chat))
            return
        # v1.9 T5: VERIFY_ENABLED=false — пример не спрашиваем.
        # v2.2 T6: и при VERIFY_SCOPE=recruiter — пример только перед
        # рекрутерскими действиями (middleware), /start сразу ведёт в меню
        if (ctx.cfg.verify_enabled and ctx.cfg.verify_scope == "all"
                and not dbuser.verified_at):
            # кулдаун верификации: новых примеров до его конца не выдаём
            left = repo.verify_lock_left(dbuser)
            if left > 0:
                await m.answer(texts.VERIFY_LOCKED.format(
                    minutes=lock_minutes(left)), reply_markup=verify_retry_kb())
                return
            task = make_task()
            await state.set_state(Verify.waiting_answer)
            await state.update_data(
                vq=task.question, va=task.answer, attempts=MAX_ATTEMPTS)
            await m.answer(texts.VERIFY_ASK.format(question=task.question))
            return
    await show_main_menu(m, state, ctx, dbuser, session)


@router.message(Command("menu"))
async def cmd_menu(m: Message, state: FSMContext, ctx: Ctx, dbuser, session):
    """Выход из любого визарда в меню (P0-2: команды не «съедаются»)."""
    await show_main_menu(m, state, ctx, dbuser, session)


@router.message(Command("cancel"))
async def cmd_cancel(m: Message, state: FSMContext, ctx: Ctx, dbuser, session):
    await state.clear()
    await m.answer(texts.CANCELLED)
    await show_main_menu(m, state, ctx, dbuser, session, greeting=False)


@router.callback_query(F.data == "gate:check")
async def gate_check(cb: CallbackQuery, ctx: Ctx, gate: Gate, dbuser, state: FSMContext,
                     session):
    # сброс кэша перед проверкой: иначе только что подписавшийся
    # получал старый негативный ответ до 5 минут
    gate.invalidate(cb.from_user.id)
    subscribed = await gate.check(ctx.bot, cb.from_user.id)
    if subscribed is None:
        # v1.4: сбой Telegram API — не клевещем «ещё не подписаны»
        await cb.answer("⏳ Не получилось проверить подписку — "
                        "попробуйте ещё раз через минуту", show_alert=True)
        return
    if not subscribed:
        await cb.answer("🔒 Ещё не подписаны", show_alert=True)
        return
    await cb.answer()
    # v1.9 T5: VERIFY_ENABLED=false — пример не спрашиваем.
    # v2.2 T6: VERIFY_SCOPE=recruiter — то же самое: сразу меню
    if (ctx.cfg.verify_enabled and ctx.cfg.verify_scope == "all"
            and not dbuser.verified_at):
        # кулдаун верификации: новых примеров до его конца не выдаём
        left = repo.verify_lock_left(dbuser)
        if left > 0:
            await cb.message.answer(texts.VERIFY_LOCKED.format(
                minutes=lock_minutes(left)), reply_markup=verify_retry_kb())
            return
        task = make_task()
        await state.set_state(Verify.waiting_answer)
        await state.update_data(vq=task.question, va=task.answer, attempts=MAX_ATTEMPTS)
        await cb.message.answer(texts.GATE_OK)
        await cb.message.answer(texts.VERIFY_ASK.format(question=task.question))
        return
    await cb.message.answer(texts.GATE_OK)
    await show_main_menu(cb.message, state, ctx, dbuser, session)


async def menu_body(ctx: Ctx, session, dbuser) -> tuple[str, bool, bool]:
    """Текст главного меню по реальным профилям. ("", False, False) —
    профилей ещё нет, нужен выбор роли."""
    cand = await repo.get_candidate(session, dbuser.id)
    rec = await repo.get_recruiter(session, dbuser.id)
    if not cand and not rec:
        return "", False, False
    parts = []
    if cand:
        parts.append(texts.MENU_CANDIDATE)
    if rec:
        parts.append(texts.MENU_RECRUITER)
    if dbuser.is_admin:
        parts.append(texts.MENU_ADMIN.format(
            suggestion_bot="@" + (await ctx.admin_bot.me()).username))
    return "\n\n".join(parts), bool(cand), bool(rec)


async def show_main_menu(m: Message, state: FSMContext, ctx: Ctx, dbuser,
                         session, greeting: bool = True):
    """Главное меню по реальным профилям (session обязателен: без него
    профильные пользователи видели выбор роли «Кто вы?»).

    F1.1: меню несёт постоянную reply-клавиатуру (🔎 Вакансии, 👤 Профиль,
    ⚙️ Настройки, ☰ Меню; рекрутерам — ещё ряд). v2.2 T10: под текстом
    меню — ещё и inline-кнопки всех разделов (main_menu_kb): новичку не
    нужно вводить команды. sendMessage несёт только одну разметку, поэтому
    сообщение уходит с reply-панелью, а edit_reply_markup добавляет к нему
    inline-ряды (редактирование разметки не трогает панель чата)."""
    await state.clear()
    text, has_cand, has_rec = await menu_body(ctx, session, dbuser)
    if not has_cand and not has_rec:
        await m.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())
        return
    sent = await m.answer(text, reply_markup=menu_reply_kb(has_rec))
    try:
        await m.bot.edit_message_reply_markup(
            chat_id=sent.chat.id, message_id=sent.message_id,
            reply_markup=main_menu_kb(has_cand, has_rec, dbuser.is_admin))
    except Exception:  # noqa: BLE001 — без inline-кнопок меню всё равно юзабельно
        log.warning("v2.2 T10: inline-кнопки меню не прикрепились",
                    exc_info=True)


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(texts.HELP)


@router.message(Command("privacy"))
async def cmd_privacy(m: Message):
    """T5: что мы храним и кто это видит — доступна всегда, включая
    середину любого визарда (текст не зависит от состояния)."""
    await m.answer(texts.PRIVACY_TEXT)


# ---------------------------------------------------------------- кнопки постоянной клавиатуры (F1.1)
# Только StateFilter(None): посреди визарда кнопки не перехватывают ответы.


@router.message(StateFilter(None), F.text == "🔎 Вакансии")
async def kb_vacancies(m: Message, ctx: Ctx, session):
    from app.handlers.candidate import show_vacancies
    await show_vacancies(m, ctx, session, m.from_user.id)


@router.message(StateFilter(None), F.text == "👤 Профиль")
async def kb_profile(m: Message, ctx: Ctx, session, state: FSMContext):
    await show_profile(m, ctx, session, state, m.from_user)


@router.message(StateFilter(None), F.text == "⚙️ Настройки")
async def kb_settings(m: Message, ctx: Ctx, session):
    text, kb = await _settings_screen(ctx, session, m.from_user)
    await m.answer(text, reply_markup=kb)


@router.message(StateFilter(None), F.text == "☰ Меню")
async def kb_menu(m: Message, state: FSMContext, ctx: Ctx, dbuser, session):
    await show_main_menu(m, state, ctx, dbuser, session)


@router.message(StateFilter(None), F.text == "📋 Разместить")
async def kb_post(m: Message, state: FSMContext, ctx: Ctx, session):
    """То же, что /post (рекрутер)."""
    from app.handlers.recruiter import start_post_flow
    await start_post_flow(m, state, session, ctx)


@router.message(StateFilter(None), F.text == "🔍 Кандидаты")
@router.message(StateFilter(None), F.text == "🔎 Кандидаты")
# вторая строка — legacy: кнопка из кэша reply-клавиатуры у тех, кто не
# открывал меню после v2.5 (клавиатура обновится при следующем /menu)
async def kb_candidates(m: Message, state: FSMContext, ctx: Ctx, session):
    """То же, что /search (рекрутер)."""
    from app.handlers.recruiter import start_search_flow
    await start_search_flow(m, state, session, ctx)


@router.callback_query(F.data == "menu:main")
async def menu_main(cb: CallbackQuery, state: FSMContext, ctx: Ctx, dbuser,
                    session):
    """F1.2: меню редактируется на месте, а не новым сообщением.

    v2.2 T10: вместе с текстом на месте остаются и inline-кнопки
    разделов (main_menu_kb)."""
    await cb.answer()
    text, has_cand, has_rec = await menu_body(ctx, session, dbuser)
    if not has_cand and not has_rec:
        await cb.message.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())
        return
    await safe_edit(cb, text, reply_markup=main_menu_kb(
        has_cand, has_rec, dbuser.is_admin))


# ---------------------------------------------------------------- верификация


@router.message(Verify.waiting_answer, filters.TEXT)
async def verify_answer(m: Message, state: FSMContext, ctx: Ctx, session):
    # блокировка проверяется до сравнения ответа
    user = await repo.get_user(session, m.from_user.id)
    left = repo.verify_lock_left(user)
    if left > 0:
        await state.clear()
        await m.answer(texts.VERIFY_LOCKED.format(
            minutes=lock_minutes(left)), reply_markup=verify_retry_kb())
        return
    data = await state.get_data()
    task = MathTask(question=data.get("vq", ""), answer=data.get("va"))
    attempts = int(data.get("attempts", MAX_ATTEMPTS))
    if check_answer(task, m.text):
        await repo.set_verified(session, m.from_user.id)
        data = await state.get_data()
        next_action = data.get("verify_next")
        await state.clear()
        await m.answer(texts.VERIFY_OK)
        # v2.2 T6: верификацию вызвал выбор рекрутерской роли — продолжаем
        # сценарий: снова показываем выбор роли
        if next_action == "role_pick":
            await m.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())
            return
        dbuser = await repo.get_user(session, m.from_user.id)
        await show_main_menu(m, state, ctx, dbuser, session)
        return
    attempts -= 1
    if attempts <= 0:
        # исчерпаны: блокировка на COOLDOWN_SEC, новых примеров не даём
        await repo.set_verify_lock(session, m.from_user.id, COOLDOWN_SEC)
        await state.clear()
        await m.answer(texts.VERIFY_EXHAUSTED, reply_markup=verify_retry_kb())
        return
    task = make_task()
    await state.update_data(vq=task.question, va=task.answer, attempts=attempts)
    await m.answer(texts.VERIFY_FAIL.format(
        attempts=attempts, question=task.question))


@router.callback_query(F.data == "verify:retry")
async def verify_retry(cb: CallbackQuery, state: FSMContext, session):
    await cb.answer()
    user = await repo.get_user(session, cb.from_user.id)
    left = repo.verify_lock_left(user)
    if left > 0:
        await cb.message.answer(texts.VERIFY_LOCKED.format(
            minutes=lock_minutes(left)), reply_markup=verify_retry_kb())
        return
    task = make_task()
    await state.set_state(Verify.waiting_answer)
    await state.update_data(vq=task.question, va=task.answer, attempts=MAX_ATTEMPTS)
    await cb.message.answer(texts.VERIFY_ASK.format(question=task.question))


# ---------------------------------------------------------------- выбор роли


@router.callback_query(F.data.in_(("role:cand", "role:rec", "role:both")))
async def role_pick(cb: CallbackQuery, state: FSMContext, ctx: Ctx, session):
    from app.handlers.candidate import CandW
    from app.handlers.recruiter import RecW

    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    rec = await repo.get_recruiter(session, cb.from_user.id)
    has_cand, has_rec = cand is not None, rec is not None

    # существующие профили не перезаписываем: визард затирает фото/CV/ссылки.
    # Вместо него — меню редактирования отдельных полей (B1)
    if cb.data == "role:cand":
        if has_cand:
            await cb.message.answer(
                texts.PROFILE_EXISTS_CAND,
                reply_markup=profile_edit_kb(
                    True, has_rec,
                    has_contact=bool((cand.contact or "").strip())))
            return
        # T5: сначала согласие на обработку данных — до ввода анкеты
        await state.set_state(CandW.consent)
        await cb.message.answer(texts.CONSENT_ASK, reply_markup=consent_kb())
        return
    if cb.data == "role:rec":
        if has_rec:
            await cb.message.answer(
                texts.PROFILE_EXISTS_REC,
                reply_markup=profile_edit_kb(has_cand, True))
            return
        await state.set_state(RecW.name)
        await cb.message.answer(texts.REC_NAME)
        return
    # role:both — визарды только для отсутствующих профилей
    if has_cand and has_rec:
        await cb.message.answer(
            texts.PROFILE_EXISTS_BOTH,
            reply_markup=profile_edit_kb(
                True, True, has_contact=bool((cand.contact or "").strip())))
        return
    if has_cand:
        # кандидат есть — сразу недостающий профиль рекрутера
        await state.set_state(RecW.name)
        await cb.message.answer(texts.REC_NAME)
        return
    if not has_rec:
        await state.update_data(both_pending=True)
    # T5: как и в одиночном профиле кандидата — сначала согласие
    # (both_pending и прочие данные FSM сохраняются как были)
    await state.set_state(CandW.consent)
    await cb.message.answer(texts.CONSENT_ASK, reply_markup=consent_kb())


@router.callback_query(F.data == "role:switch")
async def role_switch(cb: CallbackQuery, session):
    await cb.answer()
    await cb.message.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())


# ---------------------------------------------------------------- профиль / настройки


async def show_profile(m_or_cb, ctx: Ctx, session, state: FSMContext,
                       user) -> None:
    """Карточки профилей + меню редактирования (B1.1: /profile и profile:view).

    Кандидату без контакта — предупреждение (B4): рекрутеры смогут только
    поставить лайк. v2.2 T5: быстрый старт мог оставить анкету пустой
    (нет должности и «о себе») — предупреждаем «рекрутеры вас не видят»
    и даём кнопку «Заполнить анкету» в дополнение к обычным полям.
    """
    m = m_or_cb.message if isinstance(m_or_cb, CallbackQuery) else m_or_cb
    cand = await repo.get_candidate(session, user.id)
    rec = await repo.get_recruiter(session, user.id)
    if not cand and not rec:
        await m.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())
        return
    if cand:
        await send_candidate_card(ctx.bot, session, user.id, cand,
                                  user.id, self_view=True)
        needs_fill = (not (cand.title or "").strip()
                      and not (cand.about or "").strip())
        if needs_fill:
            await m.answer(texts.CAND_PROFILE_EMPTY_WARN)
        if not (cand.contact or "").strip():
            await m.answer(texts.PROFILE_NO_CONTACT_WARN)
    if rec:
        # html.quote: имя/компания/контакт — пользовательский ввод, при
        # parse_mode=HTML символы «<>&» ломали разметку (can't parse entities).
        who = html.quote(rec.display_name)
        if rec.company:
            who += f" · {html.quote(rec.company)}"
        await m.answer(
            f"🧑‍💼 <b>Ваш профиль рекрутера</b>\n\n{who}\n"
            f"Контакт: {html.quote(rec.contact)}")
    await m.answer(
        texts.PROFILE_TITLE,
        reply_markup=profile_edit_kb(
            has_cand=bool(cand), has_rec=bool(rec),
            has_contact=bool(cand and (cand.contact or "").strip()),
            cand_needs_fill=bool(cand and not (cand.title or "").strip()
                                 and not (cand.about or "").strip())))


@router.message(Command("profile"))
async def cmd_profile(m: Message, ctx: Ctx, session, state: FSMContext):
    await show_profile(m, ctx, session, state, m.from_user)


@router.callback_query(F.data == "profile:view")
async def profile_view(cb: CallbackQuery, ctx: Ctx, session, state: FSMContext):
    await cb.answer()
    await show_profile(cb, ctx, session, state, cb.from_user)


# --- редактирование полей (B1) ---

_CAND_FIELDS = {"name", "title", "about", "cv", "links", "media",
                "country", "contact"}
_REC_FIELDS = {"name", "company", "about", "contact"}


@router.callback_query(CandEdit.value, F.data == "pe:c:contact_tg")
async def pe_cand_contact_tg(cb: CallbackQuery, state: FSMContext, session,
                             ctx: Ctx):
    """«Взять из Telegram»: подставить @username пользователя (B1.5).

    Зарегистрирован ДО общего pe:c:* — иначе его съедает startswith-фильтр.
    """
    await cb.answer()
    username = cb.from_user.username or ""
    if not username:
        await cb.message.answer(texts.PROFILE_NO_TG_USERNAME)
        return
    cand = await repo.get_candidate(session, cb.from_user.id)
    if cand:
        cand.contact = f"@{username}"
    await state.clear()
    await cb.message.answer("✅ Контакт обновлён.")
    await show_profile(cb, ctx, session, state, cb.from_user)


@router.callback_query(F.data.startswith("pe:c:"))
async def pe_candidate(cb: CallbackQuery, state: FSMContext, session,
                       ctx: Ctx, dbuser):
    """Кнопка поля профиля кандидата: pe:c:<field> | pe:c:delete | ..."""
    field = cb.data.split(":", 2)[2]
    if field == "delete":
        await cb.answer()
        await cb.message.answer(texts.PROFILE_DELETE_CONFIRM,
                                reply_markup=confirm_delete_kb("c"))
        return
    if field == "delete_ok":
        await cb.answer()
        await repo.delete_candidate(session, cb.from_user.id)
        # v1.9 T3: после удаления анкеты FSM-хвосты визарда не должны
        # пережить профиль — состояние чистим до показа меню
        await state.clear()
        await cb.message.answer(texts.PROFILE_DELETED_CAND)
        await show_main_menu(cb.message, state, ctx, dbuser, session,
                             greeting=False)
        return
    if field not in _CAND_FIELDS:
        await cb.answer()
        return
    cand = await repo.get_candidate(session, cb.from_user.id)
    if cand is None:
        await cb.answer("Профиль кандидата не найден", show_alert=True)
        return
    await cb.answer()
    await state.set_state(CandEdit.value)
    await state.update_data(edit_field=field)
    ask = texts.PROFILE_EDIT_ASK_CANDIDATE[field]
    kb = None
    if field == "contact":
        # B1.5: контакт можно взять из Telegram одной кнопкой
        from app.keyboards import _kb, cb as _cbb
        kb = _kb([[_cbb(texts.TAKE_FROM_TELEGRAM_BTN, "pe:c:contact_tg")]])
    await cb.message.answer(ask, reply_markup=kb)


@router.callback_query(F.data.startswith("pe:r:"))
async def pe_recruiter(cb: CallbackQuery, state: FSMContext, session,
                       ctx: Ctx, dbuser):
    """Кнопка поля профиля рекрутера: pe:r:<field> | pe:r:delete | ..."""
    field = cb.data.split(":", 2)[2]
    if field == "delete":
        await cb.answer()
        await cb.message.answer(texts.PROFILE_DELETE_CONFIRM,
                                reply_markup=confirm_delete_kb("r"))
        return
    if field == "delete_ok":
        await cb.answer()
        await repo.delete_recruiter(session, cb.from_user.id)
        await cb.message.answer(texts.PROFILE_DELETED_REC)
        await show_main_menu(cb.message, state, ctx, dbuser, session,
                             greeting=False)
        return
    if field not in _REC_FIELDS:
        await cb.answer()
        return
    rec = await repo.get_recruiter(session, cb.from_user.id)
    if rec is None:
        await cb.answer("Профиль рекрутера не найден", show_alert=True)
        return
    await cb.answer()
    await state.set_state(RecEdit.value)
    await state.update_data(edit_field=field)
    await cb.message.answer(texts.PROFILE_EDIT_ASK_RECRUITER[field])


@router.callback_query(F.data == "pe:cancel")
async def pe_cancel(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.clear()
    await cb.message.answer(texts.CANCELLED)


# --- приём нового значения поля (B1.4) ---

# поле FSM → колонка CandidateProfile (name ≠ display_name!)
_CAND_COL = {"name": "display_name", "title": "title", "about": "about",
             "links": "links", "country": "country"}
_CAND_TEXT_MAX = {"name": 120, "title": 120, "about": 4000,
                  "links": 500, "country": 60}


async def _show_updated_profile(m: Message, ctx: Ctx, session,
                                state: FSMContext, user) -> None:
    await state.clear()
    await m.answer("✅ Сохранено. Обновлённая карточка:")
    await show_profile(m, ctx, session, state, user)


@router.message(CandEdit.value, filters.TEXT_OR_SKIP)
async def cand_edit_value(m: Message, state: FSMContext, ctx: Ctx, session):
    """Новое значение текстового поля профиля кандидата."""
    data = await state.get_data()
    field = data.get("edit_field", "")
    text = (m.text or "").strip()
    skipped = text.startswith("/skip")
    cand = await repo.get_candidate(session, m.from_user.id)
    if cand is None:
        await state.clear()
        await m.answer(texts.PROFILE_NO_PROFILES)
        return
    if field == "about":
        # A1: минимум берём из конфига (CAND_ABOUT_MIN), а не из константы —
        # визард и редактирование проверяют одно и то же
        min_chars = ctx.cfg.cand_about_min
        if skipped or len(text) < min_chars:
            await m.answer(
                f"Слишком коротко: {len(text)} символов из {min_chars}. "
                "Расскажите чуть подробнее — опыт, стек, чего хотите.")
            return
        cand.about = text[:_CAND_TEXT_MAX["about"]]
    elif field == "contact":
        if skipped:
            await m.answer(texts.CONTACT_INVALID)
            return
        normalized = normalize_tg_contact(text)
        if normalized is None:
            await m.answer(texts.CONTACT_INVALID)
            return
        cand.contact = f"@{normalized[0]}"[:120]
    elif field in ("links",):
        cand.links = "" if skipped else text[:_CAND_TEXT_MAX["links"]]
    elif field == "cv":
        if not skipped:
            await m.answer(texts.CAND_CV_INVALID)
            return
        # /skip убирает CV из профиля
        cand.cv_blob = None
        cand.cv_file_id = ""
        cand.cv_file_name = ""
    elif field == "media":
        if not skipped:
            await m.answer(texts.NEED_PHOTO)
            return
        # /skip убирает фото и видео
        cand.photo_blob = None
        cand.photo_file_id = ""
        cand.video_file_id = ""
    elif field in _CAND_TEXT_MAX:
        if skipped or not text:
            await m.answer(texts.NEED_TEXT)
            return
        setattr(cand, _CAND_COL[field], text[:_CAND_TEXT_MAX[field]])
        # v2.2 T7: страна пишется вместе с ISO-кодом (гео-фильтр)
        if field == "country":
            from app import geo
            cand.country_code = geo.country_code(text[:_CAND_TEXT_MAX["country"]])
    else:
        await state.clear()
        return
    await _show_updated_profile(m, ctx, session, state, m.from_user)


@router.message(CandEdit.value, F.document)
async def cand_edit_cv(m: Message, state: FSMContext, ctx: Ctx, session):
    """Новое CV: только документ допустимого формата (валидация как в визарде).

    v1.7 T7: байты сверяются с сигнатурой формата (app/files.py) —
    подменённый файл не сохраняется, FSM-состояние НЕ сбрасывается
    (пользователь может тут же прислать настоящий файл).

    v1.8 T9: потолок размера — из конфига (CV_MAX_MB, по умолчанию 5 МБ):
    проверяем и file_size, и фактические байты после скачивания."""
    from pathlib import PurePosixPath

    from app.files import cv_bytes_match
    from app.handlers.candidate import CV_EXTENSIONS, _download

    data = await state.get_data()
    if data.get("edit_field") != "cv":
        await m.answer(texts.NEED_TEXT)
        return
    # v1.8 T9: лимит из конфига, фактическое число — в тексте ошибки
    max_bytes = ctx.cfg.cv_max_mb * 1024 * 1024
    if (m.document.file_size or 0) > max_bytes:
        await m.answer(texts.CAND_CV_TOO_BIG.format(mb=ctx.cfg.cv_max_mb))
        return
    cand = await repo.get_candidate(session, m.from_user.id)
    if cand is None:
        await state.clear()
        return
    name = (m.document.file_name or "").lower()
    ext = PurePosixPath(name).suffix
    if ext not in CV_EXTENSIONS:
        await m.answer(texts.CAND_CV_BAD_FORMAT)
        return
    blob = await _download(ctx.bot, m.document.file_id)
    # v1.8 T9: повторная проверка по фактическим байтам (file_size мог
    # отсутствовать) — блоб едет в БД
    if blob is not None and len(blob) > max_bytes:
        await m.answer(texts.CAND_CV_TOO_BIG.format(mb=ctx.cfg.cv_max_mb))
        return
    if blob is not None and not cv_bytes_match(
            m.document.file_name or "", blob):
        # подмена содержимого: CV не сохраняем, состояние остаётся —
        # пользователь может прислать настоящий файл тем же шагом
        await m.answer(texts.CAND_CV_REJECTED.format(mb=ctx.cfg.cv_max_mb))
        return
    cand.cv_blob = blob  # None при сбое скачивания — file_id всё равно есть
    cand.cv_file_id = m.document.file_id
    cand.cv_file_name = (m.document.file_name or "cv.pdf")[:250]
    await _show_updated_profile(m, ctx, session, state, m.from_user)


@router.message(CandEdit.value, F.photo | F.video)
async def cand_edit_media(m: Message, state: FSMContext, ctx: Ctx, session):
    """Новое фото или видео профиля (как в визарде)."""
    from app.handlers.candidate import _download

    data = await state.get_data()
    if data.get("edit_field") != "media":
        await m.answer(texts.NEED_TEXT)
        return
    cand = await repo.get_candidate(session, m.from_user.id)
    if cand is None:
        await state.clear()
        return
    if m.photo:
        cand.photo_file_id = m.photo[-1].file_id
        cand.photo_blob = await _download(ctx.bot, cand.photo_file_id)
    else:
        cand.video_file_id = m.video.file_id
    await _show_updated_profile(m, ctx, session, state, m.from_user)


@router.message(CandEdit.value)
async def cand_edit_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(RecEdit.value, filters.TEXT_OR_SKIP)
async def rec_edit_value(m: Message, state: FSMContext, ctx: Ctx, session):
    """Новое значение поля профиля рекрутера."""
    data = await state.get_data()
    field = data.get("edit_field", "")
    text = (m.text or "").strip()
    skipped = text.startswith("/skip")
    rec = await repo.get_recruiter(session, m.from_user.id)
    if rec is None:
        await state.clear()
        await m.answer(texts.PROFILE_NO_PROFILES)
        return
    if field == "contact":
        if skipped:
            await m.answer(texts.CONTACT_INVALID)
            return
        normalized = normalize_tg_contact(text)
        if normalized is None:
            await m.answer(texts.CONTACT_INVALID)
            return
        rec.contact = f"@{normalized[0]}"[:120]
    elif field == "name":
        if skipped or not text:
            await m.answer(texts.NEED_TEXT)
            return
        rec.display_name = text[:120]
    elif field in ("company", "about"):
        if skipped:
            setattr(rec, field, "")
        elif not text:
            await m.answer(texts.NEED_TEXT)
            return
        else:
            setattr(rec, field, text[:2000] if field == "about" else text[:120])
    else:
        await state.clear()
        return
    await _show_updated_profile(m, ctx, session, state, m.from_user)


@router.message(RecEdit.value)
async def rec_edit_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def _settings_screen(ctx: Ctx, session, user) -> tuple[str, object]:
    cand = await repo.get_candidate(session, user.id)
    rec = await repo.get_recruiter(session, user.id)
    kb = settings_kb(
        has_cand=bool(cand), has_rec=bool(rec),
        cand_active=bool(cand and cand.active),
        want_all=bool(cand and cand.want_all),
        rec_active=bool(rec and rec.active),
        is_admin=ctx.cfg.is_admin(user.id),
        cand_searchable=bool(cand and cand.searchable),
        cand_formats=list(cand.work_formats or []) if cand else None,
        only_with_salary=bool(cand and cand.only_with_salary),
        cand_geo_mode=(cand.geo_mode if cand else "any") or "any")
    # v2.2 T7: строка с текущим гео-режимом — видна и без клавиатуры;
    # v2.2 T10: заголовок с подсказкой (состояние переключателей — на кнопках)
    text = texts.SETTINGS
    if cand:
        mode = (cand.geo_mode or "any")
        text += ("\n📍 Гео: моя страна + удалёнка"
                 if mode == "country_remote" else "\n📍 Гео: любая страна")
    return text, kb


@router.callback_query(F.data == "settings:open")
async def settings_open(cb: CallbackQuery, ctx: Ctx, session):
    """F1.2: настройки редактируются на месте."""
    await cb.answer()
    text, kb = await _settings_screen(ctx, session, cb.from_user)
    await safe_edit(cb, text, reply_markup=kb)


@router.callback_query(F.data == "settings:roles")
async def settings_roles(cb: CallbackQuery, state: FSMContext, session):
    from app.handlers.candidate import CandW

    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    await state.set_state(CandW.roles_edit)
    await state.update_data(
        sel_roles=list((cand.roles if cand else []) or []),
        sel_levels=list((cand.levels if cand else []) or []),
        page=0)
    await cb.message.answer(texts.CAND_ROLES,
                            reply_markup=roles_kb(0, set(cand.roles if cand else [])))


@router.callback_query(F.data == "settings:freq")
async def settings_freq(cb: CallbackQuery, session):
    await cb.answer()
    await cb.message.answer(texts.CAND_FREQ, reply_markup=freq_kb())


@router.callback_query(F.data == "wantall:toggle")
async def wantall_toggle(cb: CallbackQuery, session):
    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    if not cand:
        await cb.message.answer("Сначала заполните профиль кандидата.")
        return
    cand.want_all = not cand.want_all
    await cb.message.answer(
        texts.CAND_WANT_ALL_ON if cand.want_all else texts.CAND_WANT_ALL_OFF)


@router.callback_query(F.data == "settings:fmt")
async def settings_formats(cb: CallbackQuery, state: FSMContext, session):
    """v1.4: экран мультивыбора формата работы.

    FSM-состояние не нужно: выбор живёт в данных (sel_formats), экраны
    переключаются safe_edit на одном сообщении."""
    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    if not cand:
        await cb.message.answer(texts.PROFILE_NO_CAND)
        return
    await state.update_data(sel_formats=list(cand.work_formats or []))
    await safe_edit(cb, texts.CAND_FORMATS,
                    reply_markup=cand_formats_kb(set(cand.work_formats or [])))


@router.callback_query(F.data.startswith("cf:"))
async def cand_format_toggle(cb: CallbackQuery, state: FSMContext):
    """Переключить один формат в мультивыборе (cf:any — сбросить всё)."""
    code = cb.data.split(":", 1)[1]
    data = await state.get_data()
    sel = set(data.get("sel_formats", []))
    if code == "any":
        sel.clear()          # «Любой формат» — сброс выбора
    elif code in ("remote", "hybrid", "onsite"):
        if code in sel:
            sel.discard(code)
        else:
            sel.add(code)
    await state.update_data(sel_formats=sorted(sel))
    titles = [t for s, t in _FORMAT_TITLES.items() if s in sel]
    await cb.answer("Форматы: %s" % (" · ".join(titles) or "любой"))
    await safe_edit(cb, texts.CAND_FORMATS,
                    reply_markup=cand_formats_kb(sel))


@router.callback_query(F.data == "cfdone")
async def cand_format_done(cb: CallbackQuery, state: FSMContext, ctx: Ctx,
                           session):
    """«Готово»: сохранить форматы и вернуться на экран настроек."""
    cand = await repo.get_candidate(session, cb.from_user.id)
    if not cand:
        await cb.answer(texts.PROFILE_NO_CAND, show_alert=True)
        return
    data = await state.get_data()
    sel = sorted(set(data.get("sel_formats", [])))
    cand.work_formats = sel
    await cb.answer()
    text, kb = await _settings_screen(ctx, session, cb.from_user)
    await safe_edit(cb, text, reply_markup=kb)


@router.callback_query(F.data == "salary:toggle")
async def salary_only_toggle(cb: CallbackQuery, ctx: Ctx, session):
    """v1.4: «только вакансии с зарплатой» — тоггл с перерисовкой экрана
    настроек на месте (новое сообщение не шлём)."""
    cand = await repo.get_candidate(session, cb.from_user.id)
    if not cand:
        await cb.answer(texts.PROFILE_NO_CAND, show_alert=True)
        return
    cand.only_with_salary = not cand.only_with_salary
    await cb.answer(texts.CAND_SALARY_ONLY_ON if cand.only_with_salary
                    else texts.CAND_SALARY_ONLY_OFF)
    text, kb = await _settings_screen(ctx, session, cb.from_user)
    await safe_edit(cb, text, reply_markup=kb)


@router.callback_query(F.data == "geo:toggle")
async def geo_toggle(cb: CallbackQuery, ctx: Ctx, session):
    """v2.2 T7: гео-фильтр подбора — «любая страна» ⇄ «моя страна +
    удалёнка». Без страны в анкете фильтру не по чему работать —
    подсказываем вместо переключения."""
    cand = await repo.get_candidate(session, cb.from_user.id)
    if not cand:
        await cb.answer(texts.PROFILE_NO_CAND, show_alert=True)
        return
    if not (cand.country_code or "").strip():
        await cb.answer(
            "Укажите страну в анкете — по ней работает фильтр",
            show_alert=True)
        return
    new_mode = ("any" if (cand.geo_mode or "any") == "country_remote"
                else "country_remote")
    cand.geo_mode = new_mode
    await cb.answer("✅ Гео: моя страна + удалёнка" if new_mode == "country_remote"
                    else "✅ Гео: любая страна")
    text, kb = await _settings_screen(ctx, session, cb.from_user)
    await safe_edit(cb, text, reply_markup=kb)


@router.callback_query(F.data == "vis:toggle")
async def vis_toggle(cb: CallbackQuery, session):
    """v1.2: скрыть/показать анкету рекрутерам — отдельно от active.
    Лента вакансий и подборка не трогаются."""
    await cb.answer()
    new = await repo.toggle_candidate_searchable(session, cb.from_user.id)
    if new is None:
        await cb.message.answer(texts.PROFILE_NO_CAND)
        return
    await cb.message.answer(texts.SEARCHABLE_ON if new else texts.SEARCHABLE_OFF)


@router.callback_query(F.data == "deact:cand")
async def deact_cand(cb: CallbackQuery, session):
    """Вкл/выкл профиль кандидата — отдельно от рекрутера (A5)."""
    await cb.answer()
    new = await repo.toggle_candidate_active(session, cb.from_user.id)
    if new is None:
        await cb.message.answer(texts.PROFILE_NO_CAND)
        return
    await cb.message.answer(
        texts.ACTIVATED if new else texts.DEACTIVATED_CAND)


@router.callback_query(F.data == "deact:rec")
async def deact_rec(cb: CallbackQuery, session):
    """Вкл/выкл профиль рекрутера — отдельно от кандидата (A5)."""
    await cb.answer()
    new = await repo.toggle_recruiter_active(session, cb.from_user.id)
    if new is None:
        await cb.message.answer(texts.PROFILE_NO_REC)
        return
    await cb.message.answer(
        texts.ACTIVATED if new else texts.DEACTIVATED_REC)


@router.callback_query(F.data == "deact:toggle")
async def deact_toggle(cb: CallbackQuery, session):
    """Обратно совместимый алиас (старые сообщения в чатах): переключает
    оба существующих профиля сразу, как до A5."""
    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    rec = await repo.get_recruiter(session, cb.from_user.id)
    msgs = []
    if cand:
        new = await repo.toggle_candidate_active(session, cb.from_user.id)
        msgs.append(texts.ACTIVATED if new else texts.DEACTIVATED_CAND)
    if rec:
        new = await repo.toggle_recruiter_active(session, cb.from_user.id)
        msgs.append(texts.ACTIVATED if new else texts.DEACTIVATED_REC)
    if not msgs:
        msgs = ["Профилей ещё нет — /start, чтобы создать."]
    await cb.message.answer("\n".join(msgs))


# ---------------------------------------------------------------- выбор ролей/уровней (общие колбэки)


@router.callback_query(F.data.startswith("cr:"))
async def cand_role_toggle(cb: CallbackQuery, state: FSMContext):
    _, slug, page = cb.data.split(":", 2)
    data = await state.get_data()
    sel = set(data.get("sel_roles", []))
    if slug in sel:
        sel.discard(slug)
    else:
        sel.add(slug)
    await state.update_data(sel_roles=sorted(sel))
    await cb.answer("Выбрано ролей: %d" % len(sel))
    await cb.message.edit_reply_markup(
        reply_markup=roles_kb(int(page), sel))


@router.callback_query(F.data.startswith("crp:"))
async def cand_role_page(cb: CallbackQuery, state: FSMContext):
    if cb.data.endswith("noop"):
        await cb.answer()
        return
    page = int(cb.data.split(":")[1])
    data = await state.get_data()
    await state.update_data(page=page)
    await cb.answer()
    await cb.message.edit_reply_markup(
        reply_markup=roles_kb(page, set(data.get("sel_roles", []))))


@router.callback_query(F.data == "crdone")
async def cand_role_done(cb: CallbackQuery, state: FSMContext, session):
    from app.handlers.candidate import CandW

    data = await state.get_data()
    sel = sorted(set(data.get("sel_roles", [])))
    if not sel:
        await cb.answer("Выберите хотя бы одну роль", show_alert=True)
        return
    await cb.answer()
    current = await state.get_state()
    if current == CandW.roles_edit.state:
        cand = await repo.get_candidate(session, cb.from_user.id)
        if cand:
            cand.roles = sel
        # после редактирования сразу спросим уровни (их тоже можно сменить)
        await state.set_state(CandW.levels_edit)
        await cb.message.answer(texts.CAND_LEVELS,
                                reply_markup=levels_kb(set(data.get("sel_levels", []))))
        return
    await state.set_state(CandW.levels)
    await cb.message.answer(texts.CAND_LEVELS,
                            reply_markup=levels_kb(set(data.get("sel_levels", []))))


@router.callback_query(F.data.startswith("lv:"))
async def cand_level_toggle(cb: CallbackQuery, state: FSMContext):
    code = cb.data.split(":")[1]
    data = await state.get_data()
    sel = set(data.get("sel_levels", []))
    if code in sel:
        sel.discard(code)
    else:
        sel.add(code)
    await state.update_data(sel_levels=sorted(sel))
    await cb.answer("Уровни: %s" % (", ".join(sorted(sel)) or "—"))
    await cb.message.edit_reply_markup(reply_markup=levels_kb(sel))


@router.callback_query(F.data == "lvdone")
async def cand_level_done(cb: CallbackQuery, state: FSMContext, session):
    from app.handlers.candidate import CandW

    data = await state.get_data()
    sel = sorted(set(data.get("sel_levels", [])))
    if not sel:
        await cb.answer("Выберите хотя бы один уровень", show_alert=True)
        return
    await cb.answer()
    current = await state.get_state()
    if current == CandW.levels_edit.state:
        cand = await repo.get_candidate(session, cb.from_user.id)
        if cand:
            cand.levels = sel
            await cb.message.answer("✅ Роли и уровень обновлены.")
        await state.clear()
        return
    # v2.2 T5: быстрый старт — после уровней сразу периодичность (Шаг 3/3);
    # страна спрашивается позже, в дополнении анкеты (по желанию)
    await state.set_state(CandW.freq)
    if not cb.from_user.username:
        await cb.message.answer(texts.CAND_NO_USERNAME)
    await cb.message.answer(texts.CAND_FREQ, reply_markup=freq_kb())


@router.callback_query(F.data.startswith("fq:"))
async def freq_pick(cb: CallbackQuery, state: FSMContext, ctx: Ctx, session):
    from app.handlers.candidate import CandW, save_candidate_from_state

    mode = cb.data.split(":")[1]
    await cb.answer()
    current = await state.get_state()
    if current == CandW.freq.state:
        # завершение быстрого старта (v2.2 T5): минимальный профиль —
        # display_name, контакт, роли, уровни, периодичность, согласие;
        # остальные поля пустые — их заполнит дополнение анкеты
        data = await state.get_data()
        await save_candidate_from_state(ctx, session, cb.from_user, data, mode)
        await finish_candidate_wizard(cb, state, ctx, session)
        return
    # смена периодичности из настроек
    cand = await repo.get_candidate(session, cb.from_user.id)
    if cand:
        cand.frequency = mode
        await cb.message.answer("✅ Периодичность обновлена: " + {
            "instant": "сразу", "daily": "раз в день", "weekly": "раз в неделю"}[mode])
    await state.clear()


async def finish_candidate_wizard(cb: CallbackQuery, state: FSMContext, ctx: Ctx,
                                  session):
    """v2.2 T5: быстрый старт завершён — «сначала ценность».

    Минимальный профиль уже сохранён: показываем первые вакансии и
    предложение дополнить анкету для рекрутеров (должность, о себе, CV,
    фото, страна — она влияет только на видимость в поиске). Итоговую
    карточку показываем не здесь (она почти пустая), а после заполнения
    анкеты. role:both: после быстрого старта сразу визард рекрутера, а
    предложение анкеты покажет его финал (rec_finish)."""
    from app.handlers.candidate import maybe_offer_candidate_extra

    data = await state.get_data()
    both_pending = bool(data.get("both_pending"))
    await state.clear()
    dbuser = await repo.get_user(session, cb.from_user.id)
    rec = await repo.get_recruiter(session, cb.from_user.id)
    if both_pending and not rec:
        # P0-3: «оба профиля» — после кандидата сразу запускаем визард рекрутера
        from app.handlers.recruiter import RecW

        await state.set_state(RecW.name)
        await cb.message.answer(
            "👤 Кандидат готов! Теперь создадим профиль рекрутера — так вы "
            "сможете и вакансии публиковать, и людей искать.\n\n"
            + texts.REC_NAME)
        return
    if rec:
        await show_main_menu(cb.message, state, ctx, dbuser, session)
    else:
        await cb.message.answer(
            texts.CAND_FAST_DONE, reply_markup=menu_reply_kb(False))
    # v2.2 T5: первая подборка сразу — вакансии до заполнения анкеты;
    # следом предложение дополнить анкету (пока она пустая)
    await maybe_offer_candidate_extra(cb.message, ctx, session,
                                       cb.from_user.id)
