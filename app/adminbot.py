"""Предложка (hrvakslol_bot): очередь вакансий на модерацию + алерты админу.

Второй Telegram-бот проекта: сюда воркер (через pump в runner.py) приносит
спарсенные вакансии и вакансии рекрутеров, админ жмёт «Одобрить/Отклонить».
Одобренная вакансия уходит в общий пул и мгновенно — подходящим кандидатам.
"""
from __future__ import annotations

import logging

from aiogram import F, Router, html
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Message

from app import repo
from app.cards import vacancy_card_html
from app.distribution import Ctx, fanout_instant

log = logging.getLogger("otw.adminbot")

router = Router(name="adminbot")


def _admin_only(ctx: Ctx, user_id: int) -> bool:
    return ctx.cfg.is_admin(user_id)


@router.message(CommandStart())
async def start(m: Message, ctx: Ctx):
    if not _admin_only(ctx, m.from_user.id):
        await m.answer("Это служебный бот модерации OpenToWork — доступ только "
                       "для администратора.")
        return
    async with ctx.sessions() as s:
        pending = await repo.pending_unpushed(s, limit=100)
        n_pending = len(pending)
    await m.answer(
        f"🛡 <b>Предложка OpenToWork</b>\n\n"
        f"Вакансий в очереди: {n_pending}\n\n"
        f"Как только появятся новые — пришлю карточками с кнопками "
        f"«Одобрить / Отклонить».")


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
    if verdict == "ok":
        await cb.answer("Одобрено — рассылаю кандидатам…")
        delivered = await fanout_instant(ctx, v)
        try:
            await cb.message.edit_text(
                cb.message.html_text + f"\n\n✅ <b>Одобрено</b> · доставлено {delivered} кандидатам",
                parse_mode="HTML", reply_markup=None)
        except Exception:  # noqa: BLE001 — старое сообщение могло уехать
            pass
    else:
        await cb.answer("Отклонено")
        try:
            await cb.message.edit_text(
                cb.message.html_text + "\n\n❌ <b>Отклонено</b>",
                parse_mode="HTML", reply_markup=None)
        except Exception:  # noqa: BLE001
            pass


async def render_moderation_card(v) -> str:
    """Карточка для предложки: та же вакансия + бейдж источника и автора."""
    from app.keyboards import moderation_kb  # noqa: F401 — кнопки шлёт pump

    base = vacancy_card_html(v, 0)
    source_line = f"\n\n📦 Источник: <b>{html.quote(v.source)}</b>"
    if v.author_user_id:
        source_line += f" · рекрутер <code>{v.author_user_id}</code>"
    return base + source_line
