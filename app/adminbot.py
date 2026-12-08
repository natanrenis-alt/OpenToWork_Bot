"""Предложка (hrvakslol_bot): очередь вакансий на модерацию + алерты админу.

Второй Telegram-бот проекта: сюда воркер (через pump в runner.py) приносит
спарсенные вакансии и вакансии рекрутеров, админ жмёт «Одобрить/Отклонить».
Одобренная вакансия уходит в общий пул и мгновенно — подходящим кандидатам
(рассылка идёт фоновой задачей, чтобы не блокировать колбэк — P0-6).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging

from aiogram import F, Router, html
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message

from app import repo, texts
from app.cards import vacancy_card_html
from app.distribution import Ctx, fanout_instant
from app.models import CandidateProfile, ResumeReport, Vacancy, VacancyReport

log = logging.getLogger("otw.adminbot")

router = Router(name="adminbot")

# живые ссылки на фоновые задачи (иначе GC может их убить на полпути)
_BG_TASKS: set[asyncio.Task] = set()


def _admin_only(ctx: Ctx, user_id: int) -> bool:
    return ctx.cfg.is_admin(user_id)


@router.message(CommandStart())
async def start(m: Message, ctx: Ctx):
    if not _admin_only(ctx, m.from_user.id):
        await m.answer("Это служебный бот модерации OpenToWork — доступ только "
                       "для администратора.")
        return
    async with ctx.sessions() as s:
        n_unpushed = len(await repo.pending_unpushed(s, limit=100))
        n_pending = await repo.count_pending(s)
    await m.answer(
        f"🛡 <b>Предложка OpenToWork</b>\n\n"
        f"В очереди на отправку: {n_unpushed}\n"
        f"Всего в статусе pending: {n_pending}\n\n"
        f"Как только появятся новые — пришлю карточками с кнопками "
        f"«Одобрить / Отклонить».\n"
        f"Если очередь застряла (например, бот долго не имел доступа "
        f"к чату) — /requeue вернёт все pending в очередь отправки.")


@router.message(Command("requeue"))
async def requeue_cmd(m: Message, ctx: Ctx):
    """Админ вручную возвращает pending-вакансии в очередь отправки."""
    if not _admin_only(ctx, m.from_user.id):
        await m.answer("Только для администратора.")
        return
    async with ctx.sessions() as s:
        n = await repo.requeue_pending(s)
        await s.commit()
    # счётчик неудач насоса живёт в runner (он импортирует adminbot —
    # импортируем лениво, по вызову)
    from app import runner

    runner._PUMP_FAILS.clear()
    await m.answer(f"Возвращено в очередь: {n}")


@router.callback_query(F.data.startswith("mod:"))
async def moderate(cb: CallbackQuery, ctx: Ctx):
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    _, vid_s, verdict = cb.data.split(":", 2)
    vid = int(vid_s)
    async with ctx.sessions() as s:
        v = await repo.decide_vacancy(s, vid, verdict == "ok", cb.from_user.id)
        if v is None:
            await cb.answer("Уже решена ранее", show_alert=False)
            return
        await s.commit()
    # текст карточки не перередактируем (было источником message is not modified
    # и переполнения 4096) — снимаем кнопки и статус шлём отдельным сообщением
    with contextlib.suppress(Exception):
        await cb.message.edit_reply_markup(reply_markup=None)
    if verdict == "ok":
        await cb.answer("Одобрено — рассылаю кандидатам…")
        status_msg = await cb.message.reply(texts.MOD_APPROVED_RUNNING)
        # колбэк не блокируется рассылкой на минуты — она в фоне
        task = asyncio.create_task(_fanout_and_report(ctx, vid, status_msg))
        _BG_TASKS.add(task)
        task.add_done_callback(_BG_TASKS.discard)
    else:
        await cb.answer("Отклонено")
        with contextlib.suppress(Exception):
            await cb.message.reply(texts.MOD_REJECTED)


async def _fanout_and_report(ctx: Ctx, vacancy_id: int, status_msg: Message) -> None:
    """Фоновый фан-аут + финальный статус в отдельном сообщении-статусе."""
    try:
        delivered = await fanout_instant(ctx, vacancy_id)
    except Exception:  # noqa: BLE001 — статус должен обновиться даже при падении
        log.exception("Фоновый фан-аут вакансии %s упал", vacancy_id)
        with contextlib.suppress(Exception):
            await ctx.admin_bot.edit_message_text(
                chat_id=status_msg.chat.id, message_id=status_msg.message_id,
                text=texts.MOD_APPROVED_FAILED)
        return
    # edit_text у объекта сообщения вне контекста фида не знает бота —
    # зовём метод явно на админ-боте
    with contextlib.suppress(Exception):
        await ctx.admin_bot.edit_message_text(
            chat_id=status_msg.chat.id, message_id=status_msg.message_id,
            text=texts.MOD_APPROVED_DONE.format(n=delivered))


# ---------------------------------------------------------------- репорты


async def _parse_report_cb(cb: CallbackQuery) -> tuple[int, str] | None:
    """rpv:{id}:hide → (id, действие). None — кривой колбэк."""
    try:
        _, rid_s, action = cb.data.split(":", 2)
        return int(rid_s), action
    except (ValueError, AttributeError):
        return None


@router.callback_query(F.data.startswith("rpv:"))
async def vacancy_report_action(cb: CallbackQuery, ctx: Ctx):
    """Кнопки на алерте репорта вакансии: скрыть вакансию / отклонить жалобу."""
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    parsed = await _parse_report_cb(cb)
    if parsed is None:
        await cb.answer("Некорректные данные", show_alert=True)
        return
    rid, action = parsed
    async with ctx.sessions() as s:
        rep = await s.get(VacancyReport, rid)
        if rep is None:
            await cb.answer(f"Репорт #{rid} не найден", show_alert=True)
            return
        if action == "hide":
            vac = await s.get(Vacancy, rep.vacancy_id)
            if vac is not None:
                vac.status = "rejected"
                vac.rejection_note = "закрыт по репорту"
            closed = await repo.close_vacancy_reports(s, rep.vacancy_id)
            await s.commit()
            await cb.answer(f"Вакансия скрыта, репортов закрыто: {closed}")
        elif action == "dismiss":
            rep.resolved = True
            await s.commit()
            await cb.answer("Жалоба отклонена")
        else:
            await cb.answer("Неизвестное действие", show_alert=True)
            return
    # убираем кнопки с алерта — действие выполнено
    with contextlib.suppress(Exception):
        await cb.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("rpr:"))
async def resume_report_action(cb: CallbackQuery, ctx: Ctx):
    """Кнопки на алерте репорта анкеты: скрыть анкету / отклонить жалобу."""
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    parsed = await _parse_report_cb(cb)
    if parsed is None:
        await cb.answer("Некорректные данные", show_alert=True)
        return
    rid, action = parsed
    async with ctx.sessions() as s:
        rep = await s.get(ResumeReport, rid)
        if rep is None:
            await cb.answer(f"Репорт #{rid} не найден", show_alert=True)
            return
        if action == "hide":
            cand = await s.get(CandidateProfile, rep.candidate_id)
            if cand is not None:
                cand.active = False
            closed = await repo.close_resume_reports(s, rep.candidate_id)
            await s.commit()
            await cb.answer(f"Анкета скрыта, репортов закрыто: {closed}")
        elif action == "dismiss":
            rep.resolved = True
            await s.commit()
            await cb.answer("Жалоба отклонена")
        else:
            await cb.answer("Неизвестное действие", show_alert=True)
            return
    with contextlib.suppress(Exception):
        await cb.message.edit_reply_markup(reply_markup=None)


def _moderation_extra(v) -> str:
    """Строка источника под карточкой: считается заранее, чтобы вместе
    с карточкой гарантированно влезть в лимит сообщения."""
    from html import escape as url_escape
    from app.roles import ROLES_BY_SLUG

    bits = [f"📦 Источник: <b>{html.quote(v.source)}</b>"]
    if v.author_user_id:
        bits.append(f"рекрутер <code>{v.author_user_id}</code>")
    role_titles = [ROLES_BY_SLUG[r].title for r in (v.roles or []) if r in ROLES_BY_SLUG]
    if role_titles:
        bits.append("роли: " + html.quote(", ".join(role_titles[:4])))
    if v.grade:
        bits.append("уровень: " + html.quote(v.grade))
    if v.url:
        bits.append(f'<a href="{url_escape(v.url, quote=True)}">оригинал</a>')
    return "\n\n" + " · ".join(bits)


async def render_moderation_card(v) -> str:
    """Карточка для предложки: вакансия (ужатая под лимит минус строка
    источника) + бейдж источника, ролей и ссылки на оригинал."""
    extra = _moderation_extra(v)
    base = vacancy_card_html(v, 0, max_len=4096 - len(extra) - 20)
    return base + extra
