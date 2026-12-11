"""Контур админа (god mode): статистика, рассылки, каналы парсинга, репорты.

Доступ — только ADMIN_IDS (проверка в каждом хендлере через фильтр).
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import F, Router, html
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app import repo, texts
from app.config import Config
from app.distribution import Ctx, run_broadcast
from app.handlers import filters
from app.keyboards import (
    admin_panel_kb, broadcast_confirm_kb, broadcast_target_kb,
)
from app.keyboards import cb as cbb

log = logging.getLogger("otw.admin")

router = Router(name="admin")

# A6.1: живые ссылки на фоновые рассылки — иначе GC может убить задачу
# на полпути (asyncio держит только слабые ссылки на задачи)
_BG_TASKS: set[asyncio.Task] = set()


class BcW(StatesGroup):
    text = State()
    confirm = State()


def is_admin(cfg: Config, user_id: int) -> bool:
    return cfg.is_admin(user_id)


# ---------------------------------------------------------------- панель


def render_stats(stats: dict, short: bool = False) -> str:
    """F2: единый рендер статистики для панели (коротко) и /stats (полно).

    Панель — первые 6 строк плюс кнопки; полный вариант добавляет доставки,
    лайки за 24ч, репорты и воронку когорты за 7 дней (v2.2 T9 — только в
    полном режиме, короткий не раздуваем)."""
    lines = [
        "🛡 <b>OpenToWork — статистика</b>",
        "",
        f"Пользователей: {stats['users']} "
        f"(+{stats['users_new_24h']} за 24ч, +{stats['users_new_7d']} за 7д)",
        f"Верифицировано: {stats['verified']} · "
        f"заблокировали бота: {stats['blocked']} · забанено: {stats['banned']}",
        f"Кандидаты: {stats['candidates']} активных · {stats['candidates_off']} скрыто"
        + (f" · {stats.get('candidates_hidden', 0)} от рекрутеров" if not short else ""),
        f"Рекрутеры: {stats['recruiters']} активных · {stats['recruiters_off']} скрыто",
        f"Вакансии: {stats['vac_approved']} опубликовано · "
        f"{stats['vac_pending']} в модерации · {stats['vac_rejected']} отклонено",
    ]
    if short:
        return "\n".join(lines)
    via = stats.get("sent_by_via", {})
    lines += [
        "",
        f"Доставок за 24ч: {stats['sent_24h']} "
        f"(инстант {via.get('instant', 0)} · день {via.get('daily', 0)} · "
        f"неделя {via.get('weekly', 0)} · лента {via.get('browse', 0)})",
        f"Лайков вакансий: {stats['vac_likes']} всего · "
        f"{stats['likes_24h']} за 24ч",
        f"Лайков анкет: {stats['resume_likes']}",
        f"Открытых репортов: {stats['reports']}",
        f"Каналов парсинга: {stats['channels']}",
    ]
    # v2.2 T9: воронка когорты за 7 дней — где теряются новички
    funnel = stats.get("funnel") or {}
    if funnel:
        lines.append("")
        started = int(funnel.get("started", 0) or 0)
        if started <= 0:
            lines.append("📊 Воронка (7 дней): нет данных")
        else:
            labels = (
                ("started", "старт"),
                ("verified", "верифицированы"),
                ("role_chosen", "выбрали роль"),
                ("cand_ready", "анкета кандидата готова"),
                ("got_vacancy", "получили вакансию"),
                ("engaged", "лайкнули/откликнулись"),
                ("returned", "вернулись на 2-й день+"),
            )
            lines.append("📊 Воронка (7 дней):")
            for key, label in labels:
                n = int(funnel.get(key, 0) or 0)
                pct = round(n * 100 / started)
                lines.append(f"{label}: {n} ({pct}% от старта)")
    # C3: пульс воркера
    worker_min = stats.get("worker_min_ago")
    if worker_min is not None:
        # v1.7 T2: сколько «ядовитых» постов/карточек упало за последний
        # проход — видно в статистике, а не только в логах; 0/нет ключа
        # (старые пульсы) — фрагмент не добавляется
        errors = int(stats.get("worker_errors", 0) or 0)
        err_part = f", ошибок: {errors}" if errors > 0 else ""
        lines.append(f"Воркер: последний проход {worker_min} мин назад, "
                     f"+{stats.get('worker_inserted', 0)} вакансий{err_part}")
        # v1.8 T5: причины пропуска постов — видно, ЧТО режет контент
        # (нет контакта/не вакансия/язык/скам/дубль/старьё); показываем
        # при наличии хотя бы одной причины, старые пульсы — без строки
        reasons = stats.get("worker_reasons") or {}
        if reasons:
            lines.append(
                "Пропуски: "
                f"нет контакта {reasons.get('no_contact', 0)} · "
                f"не вакансия {reasons.get('not_vacancy', 0)} · "
                f"язык {reasons.get('lang', 0)} · "
                f"скам {reasons.get('scam', 0)} · "
                f"дубль {reasons.get('dup', 0)} · "
                f"старьё {reasons.get('old', 0)}")
    else:
        lines.append("Воркер: нет данных (ещё не выходил на связь)")
    # v2.0 T4: пульс бота (зеркально пульсу воркера)
    bot_min = stats.get("bot_min_ago")
    if bot_min is not None:
        lines.append(f"Бот: последний тик {bot_min} мин назад")
    else:
        lines.append("Бот: нет данных")
    return "\n".join(lines)


@router.callback_query(F.data == "adm:panel")
async def adm_panel(cb: CallbackQuery, ctx: Ctx, session):
    """F1.2+F2: панель — короткая статистика (первые 6 строк) + кнопки;
    редактируется на месте."""
    if not is_admin(ctx.cfg, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    await cb.answer()
    async with ctx.sessions() as s:
        stats = await repo.admin_stats(s)
    from app.handlers.common import safe_edit
    await safe_edit(cb, render_stats(stats, short=True),
                    reply_markup=admin_panel_kb())


@router.callback_query(F.data == "adm:stats")
async def adm_stats(cb: CallbackQuery, ctx: Ctx, session):
    """F1.2+F2: полная статистика, редактируется на месте."""
    if not is_admin(ctx.cfg, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    await cb.answer()
    async with ctx.sessions() as s:
        stats = await repo.admin_stats(s)
    from app.handlers.common import safe_edit
    await safe_edit(cb, render_stats(stats), reply_markup=admin_panel_kb())


# ---------------------------------------------------------------- рассылка


@router.callback_query(F.data == "adm:broadcast")
async def adm_broadcast(cb: CallbackQuery, ctx: Ctx, state: FSMContext):
    if not is_admin(ctx.cfg, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    await cb.answer()
    await state.set_state(BcW.text)
    await cb.message.answer(texts.BROADCAST_ASK)


@router.message(Command("broadcast"))
async def cmd_broadcast(m: Message, ctx: Ctx, state: FSMContext):
    if not is_admin(ctx.cfg, m.from_user.id):
        return
    await state.set_state(BcW.text)
    await m.answer(texts.BROADCAST_ASK)


@router.message(BcW.text, filters.TEXT)
async def bc_text(m: Message, state: FSMContext):
    """Текст рассылки: сначала показываем его админу с HTML-разбором —
    невалидную разметку Telegram поймает здесь, а не на каждом чате."""
    from aiogram.exceptions import TelegramBadRequest

    text = m.text.strip()[:4000]
    try:
        await m.answer(text)
    except TelegramBadRequest as e:
        await m.answer(texts.BROADCAST_BAD_HTML.format(
            reason=html.quote(str(e))))
        return  # остаёмся в BcW.text
    await state.update_data(bc_text=text)
    await state.set_state(BcW.confirm)
    await m.answer(texts.BROADCAST_CONFIRM.format(target="выбрать ниже"),
                   reply_markup=broadcast_target_kb())


@router.callback_query(BcW.confirm, F.data.in_(("bc:all", "bc:cand", "bc:rec",
                                                "bc:cancel")))
async def bc_target(cb: CallbackQuery, ctx: Ctx, state: FSMContext, session):
    if not is_admin(ctx.cfg, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    if cb.data == "bc:cancel":
        await state.clear()
        await cb.answer("Отменено")
        return
    await cb.answer()
    target = {"bc:all": "all", "bc:cand": "cand", "bc:rec": "rec"}[cb.data]
    target_titles = {"all": "всем пользователям", "cand": "активным кандидатам",
                     "rec": "активным рекрутерам"}
    await cb.message.answer(
        texts.BROADCAST_CONFIRM.format(target=target_titles[target]),
        reply_markup=broadcast_confirm_kb())
    await state.update_data(bc_target=target)


@router.callback_query(BcW.confirm, F.data == "bc:go")
async def bc_go(cb: CallbackQuery, ctx: Ctx, state: FSMContext, session):
    if not is_admin(ctx.cfg, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    data = await state.get_data()
    text, target = data.get("bc_text", ""), data.get("bc_target", "all")
    await state.clear()
    b = await repo.create_broadcast(session, cb.from_user.id, text, target)
    bid = b.id
    await session.commit()
    await cb.answer("Запущено")
    await cb.message.answer("🚀 Рассылка запущена — отчёт придёт сюда.")
    task = asyncio.create_task(run_broadcast(ctx, bid, text, target))
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)


# ---------------------------------------------------------------- каналы парсинга


@router.callback_query(F.data == "adm:channels")
async def adm_channels(cb: CallbackQuery, ctx: Ctx, session):
    """E3: панель каналов — здоровье (🟢/🟡/🔴), +N за 7 дней, решения
    модерации, автоодобрение; кнопки вкл/выкл и авто на каждый канал.
    F1.2: редактируется на месте."""
    if not is_admin(ctx.cfg, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    await cb.answer()
    channels = await repo.list_channels(session)
    stats = await repo.channel_source_stats(session, days=7)
    # v2.0 T6: 🤝 у названия — канал доверен по истории решений
    trusted_names: set[str] = set()
    if ctx.cfg.auto_trust_enabled:
        for ch in channels:
            if await repo.channel_trusted(
                    session, ch.name, days=ctx.cfg.auto_trust_days,
                    min_decided=ctx.cfg.auto_trust_min_decided,
                    min_rate=ctx.cfg.auto_trust_min_rate):
                trusted_names.add(ch.name)
    lines = ["📺 <b>Каналы парсинга</b>\n"]
    rows: list[list] = []
    for ch in channels:
        st = stats.get(f"channel:{ch.name}",
                       {"total": 0, "approved": 0, "rejected": 0})
        if not ch.enabled:
            mark = "🔴"  # отключён (вручную или по здоровью)
        elif ch.fail_count == 0:
            mark = "🟢"
        else:
            mark = "🟡"  # 1..95 неудач подряд
        lines.append(
            f"{mark} @{html.quote(ch.name)}"
            f"{' 🤝' if ch.name in trusted_names else ''} · "
            f"+{st['total']} за 7д · "
            f"✅{st['approved']} ❌{st['rejected']} · "
            f"авто: {'да' if ch.auto_approve else 'нет'}")
        rows.append([
            cbb("Выкл" if ch.enabled else "Вкл", f"adm:ch:toggle:{ch.name}"),
            cbb("🤖 Авто: вкл" if ch.auto_approve else "🤖 Авто: выкл",
                f"adm:ch:auto:{ch.name}"),
        ])
    lines.append("\n🟢 — здоров · 🟡 — есть неудачи · 🔴 — отключён\n"
                 "Управление:\n/add_channel &lt;имя&gt; — добавить\n"
                 "/del_channel &lt;имя&gt; — убрать")
    from app.handlers.common import safe_edit
    from app.keyboards import _kb
    await safe_edit(cb, "\n".join(lines), reply_markup=_kb(rows))


@router.callback_query(F.data.startswith("adm:ch:"))
async def adm_channel_toggle(cb: CallbackQuery, ctx: Ctx, session):
    """adm:ch:auto:<name> — автоодобрение (C4); adm:ch:toggle:<name> — вкл/выкл."""
    if not is_admin(ctx.cfg, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    parts = cb.data.split(":", 3)
    if len(parts) < 4:
        await cb.answer()
        return
    action, name = parts[2], parts[3]
    if action == "auto":
        ch = await repo.toggle_channel_auto_approve(session, name)
        if ch is None:
            await cb.answer(f"Канал @{name} не найден", show_alert=True)
            return
        await cb.answer()
        await cb.message.answer(
            f"🤖 Канал @{html.quote(ch.name)}: автоодобрение "
            f"{'включено' if ch.auto_approve else 'выключено'} — вакансии с "
            f"ролями публикуются без модерации.")
        return
    # toggle: вкл/выкл канала (включение сбрасывает здоровье, E2)
    ch = await repo.toggle_channel_enabled(session, name)
    if ch is None:
        await cb.answer(f"Канал @{name} не найден", show_alert=True)
        return
    await cb.answer()
    await cb.message.answer(
        f"{'🟢 Канал' if ch.enabled else '⚪️ Канал'} @{html.quote(ch.name)} "
        f"{'включён' if ch.enabled else 'выключен'}.")


@router.message(Command("add_channel"))
async def cmd_add_channel(m: Message, ctx: Ctx, session):
    """E4: принимает @name, t.me/name, t.me/s/name, https://t.me/name —
    всё нормализуется к голому имени канала."""
    if not is_admin(ctx.cfg, m.from_user.id):
        return
    from app.parsing import normalize_channel_ref

    raw = (m.text or "").replace("/add_channel", "", 1).strip()
    name = normalize_channel_ref(raw)
    if not name:
        await m.answer("Формат: /add_channel &lt;имя_канала&gt; (например: /add_channel my_jobs)")
        return
    # живость проверяем сразу анонимным GET t.me/s/
    from app.tg_channels import ChannelClient

    client = ChannelClient()
    try:
        posts = await client.fetch_posts(name)
    except Exception as e:  # noqa: BLE001
        await m.answer(f"Канал @{html.quote(name)} не прочитался: {html.quote(str(e))}")
        return
    finally:
        await client.close()
    if not posts:
        await m.answer(f"Канал @{html.quote(name)} пуст или не публичный — не добавляю.")
        return
    ch = await repo.add_channel(session, name, added_by=m.from_user.id)
    if ch is None:
        await m.answer(f"Канал @{html.quote(name)} уже в списке.")
        return
    await m.answer(
        f"✅ Канал @{html.quote(name)} добавлен ({len(posts)} свежих постов). "
        "Воркер подхватит его в следующем проходе.")


@router.message(Command("del_channel"))
async def cmd_del_channel(m: Message, ctx: Ctx, session):
    if not is_admin(ctx.cfg, m.from_user.id):
        return
    name = (m.text or "").replace("/del_channel", "").strip().lstrip("@")
    if not name:
        await m.answer("Формат: /del_channel &lt;имя_канала&gt;")
        return
    if await repo.del_channel(session, name):
        await m.answer(f"✅ Канал @{html.quote(name)} удалён из парсинга.")
    else:
        await m.answer(f"Канала @{html.quote(name)} нет в списке.")


# ---------------------------------------------------------------- репорты


@router.callback_query(F.data == "adm:reports")
async def adm_reports(cb: CallbackQuery, ctx: Ctx, session):
    if not is_admin(ctx.cfg, cb.from_user.id):
        await cb.answer("Только для админа", show_alert=True)
        return
    await cb.answer()
    vac_rows = await repo.open_vacancy_reports(session)
    res_rows = await repo.open_resume_reports(session)
    if not vac_rows and not res_rows:
        await cb.message.answer("🚩 Открытых репортов нет.")
        return
    lines = ["🚩 <b>Открытые репорты</b>\n"]
    for rep, vac in vac_rows[:15]:
        lines.append(
            f"• #{rep.id} (вакансия) «{html.quote(vac.title[:50])}» — "
            f"{html.quote(rep.reason)} (от {rep.user_id})")
    for rep, cand in res_rows[:15]:
        who = cand.display_name or f"id{rep.candidate_id}"
        lines.append(
            f"• #{rep.id} (анкета) «{html.quote(who[:50])}» — "
            f"{html.quote(rep.reason)} (от {rep.reporter_id})")
    lines.append("\nСкрыть: /resolve &lt;id&gt; — вакансия, /resolve_r &lt;id&gt; — анкета. "
                 "Кнопки действий приходят прямо с алертом о репорте.")
    await cb.message.answer("\n".join(lines))


@router.message(Command("resolve"))
async def cmd_resolve(m: Message, ctx: Ctx, session):
    if not is_admin(ctx.cfg, m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("Формат: /resolve &lt;id репорта&gt;")
        return
    rid = int(parts[1])
    from app.models import Vacancy, VacancyReport

    rep = await session.get(VacancyReport, rid)
    if not rep:
        await m.answer(f"Репорт #{rid} не найден.")
        return
    rep.resolved = True
    vac = await session.get(Vacancy, rep.vacancy_id)
    if vac:
        vac.status = "rejected"
        vac.rejection_note = "закрыт по репорту"
    await m.answer(f"✅ Репорт #{rid} закрыт, вакансия скрыта.")


@router.message(Command("resolve_r"))
async def cmd_resolve_r(m: Message, ctx: Ctx, session):
    """Закрыть репорт на анкету и скрыть кандидата из поиска."""
    if not is_admin(ctx.cfg, m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].isdigit():
        await m.answer("Формат: /resolve_r &lt;id репорта&gt;")
        return
    rid = int(parts[1])
    from app.models import CandidateProfile, ResumeReport

    rep = await session.get(ResumeReport, rid)
    if not rep:
        await m.answer(f"Репорт #{rid} не найден.")
        return
    rep.resolved = True
    cand = await session.get(CandidateProfile, rep.candidate_id)
    if cand:
        cand.active = False
    await m.answer(f"✅ Репорт #{rid} закрыт, анкета скрыта.")


# ---------------------------------------------------------------- баны


@router.message(Command("ban"))
async def cmd_ban(m: Message, ctx: Ctx, session):
    """Настоящий бан (P0-4): пользователь вообще не обслуживается ботом.

    B8: при бане закрываются его pending/approved вакансии и деактивируются
    профили кандидата/рекрутера."""
    if not is_admin(ctx.cfg, m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].lstrip("@").isdigit():
        await m.answer("Формат: /ban &lt;telegram_id&gt;")
        return
    uid = int(parts[1].lstrip("@"))
    if ctx.cfg.is_admin(uid):
        await m.answer("Админа забанить нельзя.")
        return
    closed = await repo.set_banned(session, uid, True)
    if closed is None:
        await m.answer(f"Пользователя {uid} нет в базе.")
    else:
        await m.answer(f"🚫 Пользователь {uid} забанен — бот его больше не "
                       f"обслуживает. Закрыто вакансий: {closed}.")


@router.message(Command("unban"))
async def cmd_unban(m: Message, ctx: Ctx, session):
    if not is_admin(ctx.cfg, m.from_user.id):
        return
    parts = (m.text or "").split()
    if len(parts) < 2 or not parts[1].lstrip("@").isdigit():
        await m.answer("Формат: /unban &lt;telegram_id&gt;")
        return
    uid = int(parts[1].lstrip("@"))
    res = await repo.set_banned(session, uid, False)
    if res is None:
        await m.answer(f"Пользователя {uid} нет в базе.")
    else:
        # B8: профили и вакансии не восстанавливаем — включаются вручную
        await m.answer(f"✅ Пользователь {uid} разбанен. Профили и вакансии "
                       "не восстанавливаются — включите их вручную.")
