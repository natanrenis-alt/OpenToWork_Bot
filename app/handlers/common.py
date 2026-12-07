"""Общий контур: доступ (гейт+верификация), /start, меню, профиль, настройки.

Middleware открывает сессию БД на каждое событие и держит порядок доступа:
админ → сразу всё; обычный пользователь → подписка на канал+чат →
верификация «человек ли» → функциональность.
"""
from __future__ import annotations

import logging

from aiogram import F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message

from app import repo, texts
from app.distribution import Ctx, send_candidate_card
from app.gate import Gate
from app.handlers import filters
from app.keyboards import (
    freq_kb, gate_kb, levels_kb, main_menu_kb, roles_kb, role_choice_kb,
    settings_kb, verify_retry_kb,
)
from app.verification import MAX_ATTEMPTS, MathTask, check_answer, make_task

log = logging.getLogger("otw.common")

router = Router(name="common")


class Verify(StatesGroup):
    waiting_answer = State()


# ---------------------------------------------------------------- middleware


async def access_middleware(handler, event, data):
    """Гейт подписки + верификация + сессия БД на каждое событие.

    Админы (ADMIN_IDS) проходят без гейта и верификации — god mode.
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

        text_event = event if isinstance(event, Message) else event.message
        state: FSMContext | None = data.get("state")

        async def _ask_verify() -> None:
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
            is_start = (isinstance(event, Message)
                        and (event.text or "").startswith("/start"))
            is_gate_cb = (isinstance(event, CallbackQuery)
                          and event.data == "gate:check")
            if not (is_start or is_gate_cb):
                # гейт подписки
                if not await gate.check(ctx.bot, tg_user.id):
                    if isinstance(event, CallbackQuery):
                        await event.answer()
                    await text_event.answer(texts.GATE_FAIL, reply_markup=gate_kb(
                        ctx.cfg.gate_channel, ctx.cfg.gate_chat))
                    return
                # 2) верификация «человек»
                current = await state.get_state() if state else None
                if not dbuser.verified_at and current != Verify.waiting_answer:
                    await _ask_verify()
                    return
                # команды посреди верификации не уводят из проверки (кроме /start,
                # который сам разрулит первичный флоу) — иначе /post и др. давали
                # бы доступ без верификации
                if (not dbuser.verified_at and current == Verify.waiting_answer
                        and isinstance(event, Message)
                        and (event.text or "").startswith("/")
                        and not (event.text or "").startswith("/start")):
                    await _ask_verify()
                    return

        data["dbuser"] = dbuser
        data["session"] = session
        try:
            await handler(event, data)
            await session.commit()
        except Exception:
            await session.rollback()
            raise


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
        if not subscribed:
            await m.answer(texts.WELCOME, reply_markup=gate_kb(
                ctx.cfg.gate_channel, ctx.cfg.gate_chat))
            return
        if not dbuser.verified_at:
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
async def gate_check(cb: CallbackQuery, ctx: Ctx, gate: Gate, dbuser, state: FSMContext):
    # сброс кэша перед проверкой: иначе только что подписавшийся
    # получал старый негативный ответ до 5 минут
    gate.invalidate(cb.from_user.id)
    if not await gate.check(ctx.bot, cb.from_user.id):
        await cb.answer("🔒 Ещё не подписаны", show_alert=True)
        return
    await cb.answer()
    if not dbuser.verified_at:
        task = make_task()
        await state.set_state(Verify.waiting_answer)
        await state.update_data(vq=task.question, va=task.answer, attempts=MAX_ATTEMPTS)
        await cb.message.answer(texts.GATE_OK)
        await cb.message.answer(texts.VERIFY_ASK.format(question=task.question))
        return
    await cb.message.answer(texts.GATE_OK)
    await show_main_menu(cb.message, state, ctx, dbuser, None)


async def show_main_menu(m: Message, state: FSMContext, ctx: Ctx, dbuser,
                         session, greeting: bool = True):
    await state.clear()
    if session is not None:
        cand = await repo.get_candidate(session, dbuser.id)
        rec = await repo.get_recruiter(session, dbuser.id)
    else:
        cand = rec = None
    if not cand and not rec:
        await m.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())
        return
    parts = []
    if cand:
        parts.append(texts.MENU_CANDIDATE)
    if rec:
        parts.append(texts.MENU_RECRUITER)
    if dbuser.is_admin:
        parts.append(texts.MENU_ADMIN.format(
            suggestion_bot="@" + (await ctx.admin_bot.me()).username))
    await m.answer("\n\n".join(parts), reply_markup=main_menu_kb(
        has_cand=bool(cand), has_rec=bool(rec), is_admin=dbuser.is_admin))


@router.message(Command("help"))
async def cmd_help(m: Message):
    await m.answer(texts.HELP)


@router.callback_query(F.data == "menu:main")
async def menu_main(cb: CallbackQuery, state: FSMContext, ctx: Ctx, dbuser, session):
    await cb.answer()
    await show_main_menu(cb.message, state, ctx, dbuser, session)


# ---------------------------------------------------------------- верификация


@router.message(Verify.waiting_answer, filters.TEXT)
async def verify_answer(m: Message, state: FSMContext, ctx: Ctx, session):
    data = await state.get_data()
    task = MathTask(question=data.get("vq", ""), answer=data.get("va"))
    attempts = int(data.get("attempts", MAX_ATTEMPTS))
    if check_answer(task, m.text):
        await repo.set_verified(session, m.from_user.id)
        await state.clear()
        await m.answer(texts.VERIFY_OK)
        dbuser = await repo.get_user(session, m.from_user.id)
        await show_main_menu(m, state, ctx, dbuser, session)
        return
    attempts -= 1
    if attempts <= 0:
        await state.clear()
        await m.answer(texts.VERIFY_EXHAUSTED, reply_markup=verify_retry_kb())
        return
    task = make_task()
    await state.update_data(vq=task.question, va=task.answer, attempts=attempts)
    await m.answer(texts.VERIFY_FAIL.format(
        attempts=attempts, question=task.question))


@router.callback_query(F.data == "verify:retry")
async def verify_retry(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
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
    if cb.data == "role:rec":
        await state.set_state(RecW.name)
        await cb.message.answer(texts.REC_NAME)
        return
    # кандидат; «оба» — последовательно: сначала кандидат, потом рекрутер (P0-3)
    if cb.data == "role:both":
        await state.update_data(both_pending=True)
    await state.set_state(CandW.name)
    await cb.message.answer(texts.CAND_NAME)


@router.callback_query(F.data == "role:switch")
async def role_switch(cb: CallbackQuery, session):
    await cb.answer()
    await cb.message.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())


# ---------------------------------------------------------------- профиль / настройки


@router.callback_query(F.data == "profile:view")
async def profile_view(cb: CallbackQuery, ctx: Ctx, session, state: FSMContext):
    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    rec = await repo.get_recruiter(session, cb.from_user.id)
    if cand:
        await send_candidate_card(ctx.bot, session, cb.from_user.id, cand,
                                  cb.from_user.id, self_view=True)
    if rec:
        who = f"{rec.display_name}"
        if rec.company:
            who += f" · {rec.company}"
        await cb.message.answer(
            f"🧑‍💼 <b>Ваш профиль рекрутера</b>\n\n{who}\n"
            f"Контакт: {rec.contact}")
    if not cand and not rec:
        await cb.message.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())


@router.callback_query(F.data == "settings:open")
async def settings_open(cb: CallbackQuery, session):
    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    rec = await repo.get_recruiter(session, cb.from_user.id)
    await cb.message.answer(
        "⚙️ <b>Настройки</b>", reply_markup=settings_kb(
            active=bool(cand and cand.active),
            want_all=bool(cand and cand.want_all),
            is_recruiter=bool(rec)))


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


@router.callback_query(F.data == "deact:toggle")
async def deact_toggle(cb: CallbackQuery, session):
    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    rec = await repo.get_recruiter(session, cb.from_user.id)
    msgs = []
    if cand:
        new = await repo.toggle_candidate_active(session, cb.from_user.id)
        msgs.append(texts.ACTIVATED if new else texts.DEACTIVATED)
    if rec:
        new = await repo.toggle_recruiter_active(session, cb.from_user.id)
        msgs.append(texts.ACTIVATED if new else texts.DEACTIVATED)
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
    # обычный визард: после уровней — страна
    await state.set_state(CandW.country)
    await cb.message.answer(texts.CAND_COUNTRY)


@router.callback_query(F.data.startswith("fq:"))
async def freq_pick(cb: CallbackQuery, state: FSMContext, ctx: Ctx, session):
    from app.handlers.candidate import CandW, save_candidate_from_state

    mode = cb.data.split(":")[1]
    await cb.answer()
    current = await state.get_state()
    if current == CandW.freq.state:
        # завершение визарда: профиль пишется здесь, а не на шаге «страна» —
        # недозаполненные анкеты больше не попадают в рассылку
        data = await state.get_data()
        await save_candidate_from_state(ctx, session, cb.from_user, data, mode)
        await cb.message.answer(texts.CAND_DONE)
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
    """Профиль создан: показать карточку и меню; role:both → визард рекрутера."""
    data = await state.get_data()
    both_pending = bool(data.get("both_pending"))
    await state.clear()
    cand = await repo.get_candidate(session, cb.from_user.id)
    if cand:
        await send_candidate_card(ctx.bot, session, cb.from_user.id, cand,
                                  cb.from_user.id, self_view=True)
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
    if not rec:
        await cb.message.answer(
            "💡 Если вы также ищете кандидатов — можно завести профиль "
            "рекрутера: /start → «Сменить роль».",
            reply_markup=main_menu_kb(
                has_cand=bool(cand), has_rec=False,
                is_admin=bool(dbuser and dbuser.is_admin)))
    else:
        await show_main_menu(cb.message, state, ctx, dbuser, session)
