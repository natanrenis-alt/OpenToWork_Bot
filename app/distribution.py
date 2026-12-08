"""Дистрибуция: отправка карточек, мгновенный фан-аут, дайджесты, рассылка.

Все отправки идут через главный бот; предложка (админ-бот) — отдельно в
adminbot. Флуд-контроль: пауза cfg.send_delay между сообщениями, ожидание
Retry-After. Заблокировавшие бот пользователи помечаются blocked и
выпадают из будущих рассылок.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import repo
from .cards import _visible_len, candidate_card_caption, vacancy_card_html
from .config import Config
from .keyboards import candidate_actions_kb, digest_more_kb, vacancy_full_kb
from .models import (
    Broadcast, CandidateProfile, RecruiterProfile, User, Vacancy, utcnow,
)
from . import texts

log = logging.getLogger("otw.dist")

# Telegram: подпись к медиа не длиннее 1024 символов
CAPTION_LIMIT = 1024


@dataclass
class Ctx:
    """Общий контекст сервисов бота (кладётся в dispatcher workflow data)."""

    cfg: Config
    sessions: async_sessionmaker[AsyncSession]
    bot: Bot
    admin_bot: Bot


async def _send(bot: Bot, chat_id: int, text: str, markup=None, silent: bool = False):
    """sendMessage с ожиданием флуд-контроля (3 попытки)."""
    last: Exception | None = None
    for attempt in range(3):
        try:
            return await bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=markup,
                disable_notification=silent)
        except TelegramRetryAfter as e:
            last = e
            await asyncio.sleep(e.retry_after + 1)
    raise last if last else RuntimeError("send: попытки исчерпаны")


async def send_vacancy_card(bot: Bot, s: AsyncSession, chat_id: int, v: Vacancy,
                            user_id: int, *, silent: bool = False):
    """Карточка вакансии с кнопками ❤️/🚩. Возвращает Message."""
    likes, liked = await vacancy_like_state(s, v.id, user_id)
    html = vacancy_card_html(v, likes)
    kb = vacancy_full_kb(v.contact_url, v.contact_kind, v.id, likes, liked)
    msg = await _send(bot, chat_id, html, kb, silent=silent)
    await asyncio.sleep(0)  # точка yield
    return msg


async def vacancy_like_state(s: AsyncSession, vacancy_id: int,
                             user_id: int) -> tuple[int, bool]:
    from sqlalchemy import func, select
    from .models import VacancyLike

    likes = int(await s.scalar(
        select(func.count()).select_from(VacancyLike)
        .where(VacancyLike.vacancy_id == vacancy_id)) or 0)
    liked = bool(await s.get(VacancyLike, (user_id, vacancy_id)))
    return likes, liked


async def resume_like_state(s: AsyncSession, candidate_id: int,
                            viewer_id: int) -> tuple[int, bool]:
    from sqlalchemy import func, select
    from .models import ResumeLike

    likes = int(await s.scalar(
        select(func.count()).select_from(ResumeLike)
        .where(ResumeLike.candidate_id == candidate_id)) or 0)
    liked = bool(await s.get(ResumeLike, (viewer_id, candidate_id)))
    return likes, liked


async def send_candidate_card(bot: Bot, s: AsyncSession, chat_id: int,
                              c: CandidateProfile, viewer_id: int,
                              *, self_view: bool = False):
    """Карточка кандидата: фото (если есть) + подпись; иначе текст.

    Подпись длиннее 1024 символов Telegram не принимает к медиа — тогда
    уходим медиа без подписи и текст карточки отдельным сообщением с
    клавиатурой. Видео при наличии фото — отдельной кнопкой.
    """
    likes, liked = await resume_like_state(s, c.user_id, viewer_id)
    await ensure_blobs(s, c, "photo_blob", "cv_blob")
    caption = candidate_card_caption(c, likes)
    has_cv = bool(c.cv_blob or c.cv_file_id)
    contact_url = ""
    if c.contact.startswith("@"):
        contact_url = f"https://t.me/{c.contact.lstrip('@')}"
    elif c.contact.startswith("http"):
        contact_url = c.contact
    kb = candidate_actions_kb(c.user_id, contact_url, likes, liked, has_cv,
                              self_view, has_video=bool(c.video_file_id))
    too_long = _visible_len(caption) > CAPTION_LIMIT
    if c.photo_file_id or c.photo_blob:
        if not too_long:
            if c.photo_file_id:
                return await bot.send_photo(chat_id, photo=c.photo_file_id,
                                            caption=caption, parse_mode="HTML",
                                            reply_markup=kb)
            from aiogram.types import BufferedInputFile
            photo = BufferedInputFile(c.photo_blob, filename="photo.jpg")
            msg = await bot.send_photo(chat_id, photo=photo, caption=caption,
                                       parse_mode="HTML", reply_markup=kb)
            c.photo_file_id = msg.photo[-1].file_id if msg.photo else ""
            return msg
        # подпись не влезает к медиа — фото отдельно, текст карточки следом
        if c.photo_file_id:
            await bot.send_photo(chat_id, photo=c.photo_file_id)
        else:
            from aiogram.types import BufferedInputFile
            msg = await bot.send_photo(
                chat_id, photo=BufferedInputFile(c.photo_blob, filename="photo.jpg"))
            c.photo_file_id = msg.photo[-1].file_id if msg.photo else ""
        return await _send(bot, chat_id, caption, kb)
    if c.video_file_id:
        if too_long:
            await bot.send_video(chat_id, video=c.video_file_id)
            return await _send(bot, chat_id, caption, kb)
        return await bot.send_video(chat_id, video=c.video_file_id,
                                    caption=caption, parse_mode="HTML",
                                    reply_markup=kb)
    return await _send(bot, chat_id, caption, kb)


async def send_cv(bot: Bot, s: AsyncSession, chat_id: int, c: CandidateProfile):
    """CV кандидата документом (file_id — быстро; blob — надёжный запас)."""
    from aiogram.types import BufferedInputFile

    if c.cv_file_id:
        return await bot.send_document(chat_id, document=c.cv_file_id)
    await ensure_blobs(s, c, "cv_blob")
    if c.cv_blob:
        msg = await bot.send_document(
            chat_id, document=BufferedInputFile(c.cv_blob, filename=c.cv_file_name or "cv.pdf"))
        if msg.document:
            c.cv_file_id = msg.document.file_id or ""
        return msg
    await _send(bot, chat_id, texts.CV_EMPTY)
    return None


async def ensure_blobs(s: AsyncSession, c: CandidateProfile, *attrs: str) -> None:
    """Подгрузить deferred-колонки явно (фото/CV до 15 МБ больше не едут
    в память при любом запросе кандидатов — только тут, где они нужны)."""
    missing = [a for a in attrs if a not in c.__dict__]
    if missing:
        await s.refresh(c, attribute_names=missing)


# ---------------------------------------------------------------- мгновенная доставка

INSTANT_WINDOW_HOURS = 48  # окно «свежих» одобренных вакансий на тик


async def instant_delivery_tick(ctx: Ctx) -> int:
    """Пользователе-ориентированный цикл мгновенной доставки (A3).

    Раньше фан-аут запускался кликом админа и терялся при рестарте: часть
    кандидатов не получала вакансию, а новоявленные кандидаты — вообще
    ничего из уже одобренного. Теперь бот сам раз в INSTANT_TICK_SEC
    обходит кандидатов с frequency=instant и раздаёт им всё одобренное за
    48 часов, что ещё не отправлено. Лимиты — на пользователя: не больше
    INSTANT_MAX_PER_TICK карточек за тик и INSTANT_MAX_PER_DAY за сутки;
    остаток не теряется («Вакансии за неделю» + следующие тики).
    Возвращает число доставленных карточек.
    """
    async with ctx.sessions() as s:
        since = utcnow() - timedelta(hours=INSTANT_WINDOW_HOURS)
        recent = list(await s.scalars(
            select(Vacancy).where(
                Vacancy.status == "approved",
                Vacancy.approved_at >= since)))
        if not recent:
            return 0
        candidates = await repo.candidates_for_instant(s)
    sent_total = 0
    for c in candidates:
        try:
            sent = await _deliver_instant_to_user(ctx, c, recent)
        except TelegramForbiddenError:
            async with ctx.sessions() as s:
                await repo.mark_blocked(s, c.user_id)
                await s.commit()
            continue
        except Exception as e:  # noqa: BLE001 — один чат не роняет тик
            log.warning("Инстант-доставка: чат %s пропущен: %s", c.user_id, e)
            continue
        sent_total += sent
        if sent:
            await asyncio.sleep(ctx.cfg.send_delay)
    if sent_total:
        log.info("Инстант-доставка: %d карточек за тик", sent_total)
    return sent_total


async def _deliver_instant_to_user(ctx: Ctx, cand: CandidateProfile,
                                   recent: list[Vacancy]) -> int:
    """Доставка одному кандидату: лимиты, перечитывание статуса, коммит на карточку."""
    uid = cand.user_id
    matched = [v for v in recent if repo.candidate_matches(cand, v)]
    if not matched:
        return 0
    async with ctx.sessions() as s:
        already = await repo.sent_ids(s, uid, [v.id for v in matched])
        day_sent = await repo.sent_via_count(
            s, uid, "instant", utcnow() - timedelta(hours=24))
    todo = [v for v in matched if v.id not in already]
    day_left = max(0, ctx.cfg.instant_max_per_day - day_sent)
    todo = todo[:min(ctx.cfg.instant_max_per_tick, day_left)]
    sent = 0
    for v in todo:
        async with ctx.sessions() as s:
            # статус мог измениться между выборкой и отправкой (репорт,
            # автоскрытие, закрытие рекрутером) — перечитываем
            fresh = await repo.get_vacancy(s, v.id)
            if fresh is None or fresh.status != "approved":
                continue
            await send_vacancy_card(ctx.bot, s, uid, fresh, uid)
            try:
                await repo.add_sent(s, uid, v.id, "instant")
                await s.commit()
            except IntegrityError:
                await s.rollback()  # дубль от гонки тиков — считаем доставленным
                continue
        sent += 1
        await asyncio.sleep(ctx.cfg.send_delay)
    return sent


# ---------------------------------------------------------------- дайджесты

DIGEST_HEADER = {
    "daily": "📬 <b>Дайджест дня</b>",
    "weekly": "📬 <b>Дайджест недели</b>",
}


async def run_digests(ctx: Ctx, *, weekly: bool = True) -> dict[str, int]:
    """Ежедневные (10:00 МСК) и еженедельные (пн 10:00 МСК) дайджесты.

    Сессия и try — на каждого пользователя: Forbidden или сбой у одного
    чата не прерывает остальных и не сдвигает last_digest_at (окно не
    закрывается, недоставленное добирается кнопкой «Показать ещё»).
    """
    report = {"daily": 0, "weekly": 0, "leftover": 0}
    modes = (("daily", timedelta(hours=24)),)
    if weekly:
        modes += (("weekly", timedelta(days=7)),)
    for mode, window in modes:
        header = DIGEST_HEADER[mode]
        async with ctx.sessions() as s:
            due = [c.user_id for c in await repo.digest_due_candidates(s, mode)]
        for uid in due:
            await _run_one_digest(ctx, mode, header, window, uid, report)
    return report


async def _run_one_digest(ctx: Ctx, mode: str, header: str, window: timedelta,
                          uid: int, report: dict[str, int]) -> None:
    """Дайджест одному пользователю: своя сессия, всё тело — в одном try."""
    async with ctx.sessions() as s:
        cand = await repo.get_candidate(s, uid)
        if cand is None:
            return
        since = cand.last_digest_at or (utcnow() - window)
        vacs, total = await repo.digest_vacancies(
            s, cand, since, ctx.cfg.digest_page_size)
        if not vacs:
            await repo.mark_digest_done(s, [uid])
            await s.commit()
            return
        failed = False
        delivered = 0
        try:
            await _send(ctx.bot, uid, f"{header}\nПодходящих вакансий: {total}")
            for v in vacs:
                await send_vacancy_card(ctx.bot, s, uid, v, uid)
                await repo.add_sent(s, uid, v.id, mode)
                await s.commit()  # карточка доставлена — фиксируем сразу
                delivered += 1
                await asyncio.sleep(ctx.cfg.send_delay)
            report[mode] += 1
            if total > delivered:
                await _send(ctx.bot, uid,
                            f"⏳ В дайджесте ещё {total - delivered} вакансий",
                            digest_more_kb(mode, total - delivered))
                report["leftover"] += total - delivered
        except TelegramForbiddenError:
            failed = True
            await repo.mark_blocked(s, uid)
            await s.commit()
        except Exception as e:  # noqa: BLE001 — один чат не роняет дайджест
            failed = True
            log.warning("Дайджест %s: чат %s пропущен: %s", mode, uid, e)
            await s.rollback()
        # окно закрывается только при полной доставке без сбоев: остаток
        # добирается кнопкой «Показать ещё» (она закроет окно сама), а при
        # сбое окно остаётся открытым — недоставленное не теряется
        if not failed and total <= delivered:
            await repo.mark_digest_done(s, [uid])
            await s.commit()


async def deliver_digest_page(ctx: Ctx, user_id: int, mode: str,
                              session: AsyncSession) -> tuple[int, int]:
    """Страница остатка дайджеста по кнопке «Показать ещё».

    Возвращает (доставлено, всего было в остатке). Выборка уже исключает
    отправленное (NOT EXISTS), поэтому offset не нужен: каждая доставленная
    карточка выпадает из следующей выборки. Окно берётся из last_digest_at —
    он сдвигается только когда всё доставлено. Forbidden помечает пользователя
    blocked и пробрасывается наверх — остаток остаётся в очереди.
    """
    cand = await repo.get_candidate(session, user_id)
    if cand is None:
        return 0, 0
    since = cand.last_digest_at or (utcnow() - timedelta(days=7))
    vacs, total = await repo.digest_vacancies(
        session, cand, since, ctx.cfg.digest_page_size)
    delivered = 0
    try:
        for v in vacs:
            await send_vacancy_card(ctx.bot, session, user_id, v, user_id)
            await repo.add_sent(session, user_id, v.id, mode)
            await session.commit()
            delivered += 1
            await asyncio.sleep(ctx.cfg.send_delay)
    except TelegramForbiddenError:
        await repo.mark_blocked(session, user_id)
        await session.commit()
        raise
    return delivered, total


# ---------------------------------------------------------------- рассылка

async def broadcast_targets(s: AsyncSession, target: str) -> list[int]:
    """Аудитория рассылки. Заблокировавшие бот (blocked) и забаненные (banned)
    исключаются — отправка им всё равно не доходит."""
    if target == "cand":
        q = (
            select(CandidateProfile.user_id)
            .join(User, User.id == CandidateProfile.user_id)
            .where(CandidateProfile.active.is_(True),
                   User.blocked.is_(False), User.banned.is_(False))
        )
        return list(await s.scalars(q))
    if target == "rec":
        q = (
            select(RecruiterProfile.user_id)
            .join(User, User.id == RecruiterProfile.user_id)
            .where(RecruiterProfile.active.is_(True),
                   User.blocked.is_(False), User.banned.is_(False))
        )
        return list(await s.scalars(q))
    return await repo.all_user_ids(s)


async def run_broadcast(ctx: Ctx, broadcast_id: int, text: str, target: str) -> None:
    """Массовая рассылка с прогрессом; идёт в фоне (asyncio.create_task)."""
    async with ctx.sessions() as s:
        ids = await broadcast_targets(s, target)
        b = await s.get(Broadcast, broadcast_id)
        if b:
            b.total = len(ids)
            await s.commit()
    sent = failed = 0
    async with ctx.sessions() as s:
        for uid in ids:
            try:
                await _send(ctx.bot, uid, text)
                sent += 1
            except TelegramForbiddenError:
                await repo.mark_blocked(s, uid)
                failed += 1
            except Exception as e:  # noqa: BLE001
                failed += 1
                log.warning("Рассылка: чат %s не дошёл: %s", uid, e)
            await asyncio.sleep(ctx.cfg.broadcast_delay)
            if (sent + failed) % 50 == 0:
                await repo.update_broadcast(s, broadcast_id, sent=sent, failed=failed)
                await s.commit()
        await repo.update_broadcast(s, broadcast_id, sent=sent, failed=failed,
                                    status="done")
        await s.commit()
    log.info("Рассылка #%s [%s]: доставлено %d, не дошло %d",
             broadcast_id, target, sent, failed)
    try:
        await _send(ctx.admin_bot, ctx.cfg.admin_chat_id,
                    texts.ALERT_BROADCAST_DONE.format(
                        bid=broadcast_id, sent=sent, failed=failed))
    except Exception:  # noqa: BLE001 — админ-чат мог не открыться
        pass
