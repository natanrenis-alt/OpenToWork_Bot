"""Предложка (hrvakslol_bot): очередь вакансий на модерацию + алерты админу.

Второй Telegram-бот проекта: сюда воркер (через pump в runner.py) приносит
спарсенные вакансии и вакансии рекрутеров, админ жмёт «Одобрить/Отклонить».
Одобренная вакансия попадает в общий пул — доставка кандидатам идёт
фоновым циклом instant_delivery_tick в runner.py (A3): колбэк только
ставит статус, никакой рассылки из него не запускается.

C3: отклонение — с выбором причины (модератор видит, рекрутер получает
её в rejection_note и уведомлением); кнопка «🎭 Роли» правит теги
вакансии прямо в карточке модерации.
"""
from __future__ import annotations

import contextlib
import logging

from aiogram import F, Router, html
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from app import repo, texts
from app.cards import vacancy_card_html
from app.distribution import Ctx
from app.keyboards import (
    MOD_REJECT_REASONS, mod_reject_reasons_kb, moderation_kb,
    moderation_roles_kb,
)
from app.models import CandidateProfile, ResumeReport, Vacancy, VacancyReport
from app.roles import ROLES_BY_SLUG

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


@router.message(Command("retag"))
async def retag_cmd(m: Message, ctx: Ctx):
    """v1.8 T4: перетегировать вакансии без ролей (обновлённый словарь).

    Пересчитывает роли для pending/approved вакансий с пустыми roles;
    approved_at и доставку не трогает.
    """
    if not _admin_only(ctx, m.from_user.id):
        await m.answer("Только для администратора.")
        return
    async with ctx.sessions() as s:
        n, total = await repo.retag_empty_roles(s)
        await s.commit()
    await m.answer(f"Перетегировано: {n} из {total} без ролей")


async def _notify_recruiter(ctx: Ctx, v: Vacancy, approved: bool,
                            note: str = "") -> None:
    """Уведомление рекрутеру о решении модератора (C2.3): в основной бот.

    Forbidden (заблокировал бота) и прочие ошибки доставки проглатываются."""
    if not v.author_user_id:
        return
    title = html.quote((v.title or "")[:80])
    if approved:
        text = texts.NOTIFY_VAC_APPROVED.format(title=title)
    else:
        text = texts.NOTIFY_VAC_REJECTED.format(title=title)
        if note:
            text += f"\nПричина: {html.quote(note)}"
    try:
        await ctx.bot.send_message(v.author_user_id, text, parse_mode="HTML")
    except Exception as e:  # noqa: BLE001 — уведомление не критично
        log.debug("Уведомление рекрутера %s не дошло: %s", v.author_user_id, e)


@router.callback_query(F.data.startswith("mod:"))
async def moderate(cb: CallbackQuery, ctx: Ctx, state: FSMContext):
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    _, vid_s, verdict = cb.data.split(":", 2)
    vid = int(vid_s)
    if verdict == "no":
        # C3.1: вместо мгновенного отклонения — выбор причины
        await cb.answer()
        with contextlib.suppress(Exception):
            await cb.message.edit_reply_markup(
                reply_markup=mod_reject_reasons_kb(vid))
        return
    # B11: без ролей одобрять нельзя (MOD_REQUIRE_ROLES) — вакансия без
    # ролей видна только кандидатам с «Все вакансии» и фактически теряется
    if verdict == "ok" and ctx.cfg.mod_require_roles:
        async with ctx.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            roles_empty = v is None or not (v.roles or [])
        if roles_empty:
            if v is None:
                await cb.answer("Уже решена ранее", show_alert=False)
                return
            await cb.answer("Сначала проставьте роли 🎭", show_alert=True)
            await state.update_data({f"mr_sel:{vid}": []})
            with contextlib.suppress(Exception):
                await cb.message.answer(
                    f"🎭 <b>Роли вакансии #{vid}</b>\n\n"
                    "Вакансия без ролей видна только кандидатам с «Все "
                    "вакансии» — проставьте хотя бы одну.",
                    reply_markup=moderation_roles_kb(vid, 0, set()))
            return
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
        # доставка — фоновый цикл instant_delivery_tick (A3): колбэк не
        # блокируется, рестарт ничего не теряет, лимиты соблюдаются
        await cb.answer("Одобрено")
        with contextlib.suppress(Exception):
            await cb.message.reply(texts.MOD_APPROVED_QUEUED)
        await _notify_recruiter(ctx, v, approved=True)
    else:
        await cb.answer("Отклонено")
        with contextlib.suppress(Exception):
            await cb.message.reply(texts.MOD_REJECTED)


@router.callback_query(F.data.startswith("modr:"))
async def moderate_reject_reason(cb: CallbackQuery, ctx: Ctx):
    """C3.1: modr:<id>:<code> — отклонить с причиной (текст идёт в
    rejection_note и уведомление рекрутеру)."""
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    _, vid_s, code = cb.data.split(":", 2)
    vid = int(vid_s)
    reason = MOD_REJECT_REASONS.get(code, "")
    if code == "none":
        reason = ""
    async with ctx.sessions() as s:
        v = await repo.decide_vacancy(s, vid, False, cb.from_user.id,
                                      note=reason)
        if v is None:
            await cb.answer("Уже решена ранее", show_alert=False)
            return
        await s.commit()
    await cb.answer("Отклонено")
    with contextlib.suppress(Exception):
        await cb.message.edit_reply_markup(reply_markup=None)
    with contextlib.suppress(Exception):
        note_line = f": {reason}" if reason else ""
        await cb.message.reply(f"❌ Отклонено{note_line}")
    await _notify_recruiter(ctx, v, approved=False, note=reason)


# ---------------------------------------------------------------- правка ролей (C3.2)


@router.callback_query(F.data.startswith("mro:"))
async def moderation_roles_open(cb: CallbackQuery, ctx: Ctx, state: FSMContext):
    """«🎭 Роли» на карточке модерации: открыть мультивыбор (текущие роли
    вакансии — предвыбраны)."""
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    vid = int(cb.data.split(":")[1])
    async with ctx.sessions() as s:
        v = await repo.get_vacancy(s, vid)
        if v is None or v.status != "pending":
            await cb.answer("Вакансия уже не в модерации", show_alert=True)
            return
        current = set(v.roles or [])
    await cb.answer()
    await state.update_data({f"mr_sel:{vid}": sorted(current)})
    await cb.message.answer(
        f"🎭 <b>Роли вакансии #{vid}</b>\n\n"
        "Вакансия без ролей видна только кандидатам с «Все вакансии» — "
        "проставьте хотя бы одну.",
        reply_markup=moderation_roles_kb(vid, 0, current))


@router.callback_query(F.data.startswith("mr:"))
async def moderation_role_toggle(cb: CallbackQuery, ctx: Ctx, state: FSMContext):
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    _, vid_s, slug, page_s = cb.data.split(":", 3)
    vid, page = int(vid_s), int(page_s)
    if slug not in ROLES_BY_SLUG:
        await cb.answer("Неизвестная роль", show_alert=True)
        return
    data = await state.get_data()
    sel = set(data.get(f"mr_sel:{vid}") or [])
    sel.symmetric_difference_update({slug})
    await state.update_data({f"mr_sel:{vid}": sorted(sel)})
    await cb.answer(f"Выбрано ролей: {len(sel)}")
    with contextlib.suppress(Exception):
        await cb.message.edit_reply_markup(
            reply_markup=moderation_roles_kb(vid, page, sel))


@router.callback_query(F.data.startswith("mrp:"))
async def moderation_role_page(cb: CallbackQuery, ctx: Ctx, state: FSMContext):
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    _, vid_s, page_s = cb.data.split(":", 2)
    vid, page = int(vid_s), int(page_s)
    data = await state.get_data()
    sel = set(data.get(f"mr_sel:{vid}") or [])
    await cb.answer()
    with contextlib.suppress(Exception):
        await cb.message.edit_reply_markup(
            reply_markup=moderation_roles_kb(vid, page, sel))


@router.callback_query(F.data.startswith("mrd:"))
async def moderation_roles_done(cb: CallbackQuery, ctx: Ctx, state: FSMContext):
    """«Готово»: вакансия получает выбранные роли, клавиатура карточки
    возвращается (C3.2). B11: ролей по-прежнему нет — предупреждение
    повторяется, клавиатура выбора ролей остаётся."""
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    vid = int(cb.data.split(":")[1])
    data = await state.get_data()
    sel = sorted(set(data.get(f"mr_sel:{vid}") or []))
    async with ctx.sessions() as s:
        v = await repo.get_vacancy(s, vid)
        if v is None:
            await cb.answer("Вакансия не найдена", show_alert=True)
            return
        v.roles = [r for r in sel if r in ROLES_BY_SLUG]
        await s.commit()
    await state.update_data({f"mr_sel:{vid}": None})
    if not v.roles and ctx.cfg.mod_require_roles:
        await cb.answer("Сначала проставьте роли 🎭", show_alert=True)
        return  # клавиатура ролей остаётся на месте
    await cb.answer("Роли обновлены")
    with contextlib.suppress(Exception):
        await cb.message.edit_text(
            f"✅ Роли вакансии #{vid} обновлены: "
            f"{html.quote(', '.join(ROLES_BY_SLUG[r].title for r in v.roles) or '—')}",
            reply_markup=moderation_kb(vid))


@router.callback_query(F.data.startswith("recmod:"))
async def recruiter_moderation(cb: CallbackQuery, ctx: Ctx):
    """v1.2: recmod:<uid>:ok|no — решение по новому рекрутеру.

    Активация открывает доступ к поиску анкет и уведомляет рекрутера;
    отклонение оставляет профиль выключенным. Повторная отправка карточки
    невозможна (визард переспрашивает только при создании профиля) —
    рекрутер может удалить профиль и пройти визард заново."""
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    _, uid_s, verdict = cb.data.split(":", 2)
    uid = int(uid_s)
    approved = verdict == "ok"
    async with ctx.sessions() as s:
        rec = await repo.set_recruiter_active(s, uid, approved)
        if rec is None:
            await cb.answer("Профиль рекрутера не найден", show_alert=True)
            return
        await s.commit()
    with contextlib.suppress(Exception):
        await cb.message.edit_reply_markup(reply_markup=None)
    await cb.answer("Активирован" if approved else "Отклонён")
    with contextlib.suppress(Exception):
        await cb.message.reply(
            texts.REC_ACTIVATED if approved else "❌ Рекрутер отклонён — "
            "доступ к анкетам остался закрыт.")
    try:
        await ctx.bot.send_message(
            uid, texts.REC_ACTIVATED if approved else texts.REC_DENIED,
            parse_mode="HTML")
    except Exception as e:  # noqa: BLE001 — уведомление не критично
        log.debug("Уведомление рекрутеру %s не дошло: %s", uid, e)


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


@router.callback_query(F.data.startswith("rest:"))
async def restore_hidden_vacancy(cb: CallbackQuery, ctx: Ctx):
    """B7: «Вернуть в публикацию» на алерте об автоскрытии — hidden →
    approved (без повторной рассылки: approved_at не меняется)."""
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    vid = int(cb.data.split(":")[1])
    async with ctx.sessions() as s:
        v = await repo.restore_vacancy(s, vid)
        if v is None:
            await cb.answer("Вакансия не найдена или не скрыта", show_alert=True)
            return
        await s.commit()
    await cb.answer("Вакансия возвращена")
    with contextlib.suppress(Exception):
        await cb.message.edit_reply_markup(reply_markup=None)
    with contextlib.suppress(Exception):
        await cb.message.reply(
            f"✅ Вакансия #{vid} снова в публикации — репорты по ней закрыты.")


@router.callback_query(F.data.startswith("keep:"))
async def keep_hidden_vacancy(cb: CallbackQuery, ctx: Ctx):
    """B7: «Оставить скрытой» — репорты закрываются, кнопки убираются."""
    if not _admin_only(ctx, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    vid = int(cb.data.split(":")[1])
    async with ctx.sessions() as s:
        closed = await repo.close_vacancy_reports(s, vid)
        await s.commit()
    await cb.answer(f"Оставлена скрытой, репортов закрыто: {closed}")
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
                # v1.2: скрываем и от рекрутеров (searchable), и из подбора —
                # жалоба заслужила оба флага, лента рекрутеру-жертве не нужна
                cand.active = False
                cand.searchable = False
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


def _moderation_extra(v, author_username: str = "") -> str:
    """Строка источника под карточкой: считается заранее, чтобы вместе
    с карточкой гарантированно влезть в лимит сообщения.

    B6: если контакт вакансии не совпадает с username автора — предупреждение
    (рекрутер может указать чужой @username, модератор этого не видел).

    v1.5: ссылка «оригинал» переехала в подвал базовой карточки (её видит
    и кандидат) — здесь дубль больше не добавляем."""
    bits = [f"📦 Источник: <b>{html.quote(v.source)}</b>"]
    if v.author_user_id:
        bits.append(f"рекрутер <code>{v.author_user_id}</code>")
        a = (author_username or "").strip().lstrip("@").lower()
        c = (v.contact_value or "").strip().lstrip("@").lower()
        if a != c:
            who = (author_username or "").strip().lstrip("@") or "нет"
            bits.append(
                f"⚠️ контакт @{html.quote((v.contact_value or '').lstrip('@'))} "
                f"≠ username автора @{html.quote(who)}")
    role_titles = [ROLES_BY_SLUG[r].title for r in (v.roles or []) if r in ROLES_BY_SLUG]
    if role_titles:
        bits.append("роли: " + html.quote(", ".join(role_titles[:4])))
    else:
        # C3.2: вакансия без ролей видна только кандидатам с «Все вакансии»
        bits.append("⚠️ роли не определены")
    if v.grade:
        bits.append("уровень: " + html.quote(v.grade))
    return "\n\n" + " · ".join(bits)


async def render_moderation_card(v, author_username: str = "") -> str:
    """Карточка для предложки: вакансия (ужатая под лимит минус строка
    источника) + бейдж источника и ролей (ссылка «оригинал» — в подвале
    базовой карточки, видна и кандидату; v1.5).

    v1.4: эвристика антискама (app/scam.py) — при score ≥ SCAM_FLAG_SCORE
    в карточке появляется предупреждение с причинами. Порог блокировки
    (SCAM_BLOCK_SCORE) отсекает тексты ещё до вставки, сюда доходят
    только «подозрительные» (обычно 2–3 балла)."""
    from app.scam import SCAM_FLAG_SCORE, scam_check

    extra = _moderation_extra(v, author_username)
    verdict = scam_check(f"{v.title}\n{v.description}")
    if verdict.score >= SCAM_FLAG_SCORE:
        extra += ("\n⚠️ <b>Возможный скам:</b> "
                  + html.quote(", ".join(verdict.reasons)))
    base = vacancy_card_html(v, 0, max_len=4096 - len(extra) - 20)
    return base + extra
