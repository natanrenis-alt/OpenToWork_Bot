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
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import repo
from .cards import candidate_card_caption, vacancy_card_html
from .config import Config
from .keyboards import candidate_actions_kb, digest_more_kb, vacancy_full_kb
from .models import (
    Broadcast, CandidateProfile, RecruiterProfile, Vacancy, utcnow,
)
from . import texts

log = logging.getLogger("otw.dist")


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
    """Карточка кандидата: фото (если есть) + подпись; иначе текст."""
    likes, liked = await resume_like_state(s, c.user_id, viewer_id)
    caption = candidate_card_caption(c, likes)
    has_cv = bool(c.cv_blob or c.cv_file_id)
    contact_url = ""
    if c.contact.startswith("@"):
        contact_url = f"https://t.me/{c.contact.lstrip('@')}"
    elif c.contact.startswith("http"):
        contact_url = c.contact
    kb = candidate_actions_kb(c.user_id, contact_url, likes, liked, has_cv, self_view)
    if c.photo_file_id:
        return await bot.send_photo(chat_id, photo=c.photo_file_id, caption=caption,
                                    parse_mode="HTML", reply_markup=kb)
    if c.photo_blob:
        from aiogram.types import BufferedInputFile
        photo = BufferedInputFile(c.photo_blob, filename="photo.jpg")
        msg = await bot.send_photo(chat_id, photo=photo, caption=caption,
                                   parse_mode="HTML", reply_markup=kb)
        c.photo_file_id = msg.photo[-1].file_id if msg.photo else ""
        return msg
    return await _send(bot, chat_id, caption, kb)


async def send_cv(bot: Bot, s: AsyncSession, chat_id: int, c: CandidateProfile):
    """CV кандидата документом (file_id — быстро; blob — надёжный запас)."""
    from aiogram.types import BufferedInputFile

    if c.cv_file_id:
        return await bot.send_document(chat_id, document=c.cv_file_id)
    if c.cv_blob:
        msg = await bot.send_document(
            chat_id, document=BufferedInputFile(c.cv_blob, filename=c.cv_file_name or "cv.pdf"))
        if msg.document:
            c.cv_file_id = msg.document.file_id or ""
        return msg
    await _send(bot, chat_id, texts.CV_EMPTY)
    return None


# ---------------------------------------------------------------- фан-аут

async def fanout_instant(ctx: Ctx, vacancy_id: int) -> int:
    """Одобрена вакансия → мгновенная доставка кандидатам с frequency=instant.

    P0-6: отдельная сессия на кандидата с коммитом после каждой отправки —
    сбой одного чата или падение процесса не теряет остальных, а уже
    отправленное не дублируется при повторном прогоне.
    """
    sent = 0
    async with ctx.sessions() as s:
        v = await repo.get_vacancy(s, vacancy_id)
        if v is None:
            return 0
        targets = [c for c in await repo.candidates_for_instant(s)
                   if repo.candidate_matches(c, v)]
    for c in targets:
        try:
            async with ctx.sessions() as s:
                if await repo.sent_ids(s, c.user_id, [vacancy_id]):
                    continue  # уже доставлено ранее — не дублируем
                fresh = await repo.get_vacancy(s, vacancy_id)
                await send_vacancy_card(ctx.bot, s, c.user_id, fresh, c.user_id)
                await repo.add_sent(s, c.user_id, vacancy_id, "instant")
                await s.commit()
                sent += 1
        except TelegramForbiddenError:
            async with ctx.sessions() as s:
                await repo.mark_blocked(s, c.user_id)
                await s.commit()
        except Exception as e:  # noqa: BLE001 — один чат не роняет фан-аут
            log.warning("Фан-аут: чат %s пропущен: %s", c.user_id, e)
        await asyncio.sleep(ctx.cfg.send_delay)
    if sent:
        log.info("Фан-аут: вакансия %s доставлена %d кандидатам", vacancy_id, sent)
    return sent


# ---------------------------------------------------------------- дайджесты

DIGEST_HEADER = {
    "daily": "📬 <b>Дайджест дня</b>",
    "weekly": "📬 <b>Дайджест недели</b>",
}


async def run_digests(ctx: Ctx, *, weekly: bool = True) -> dict[str, int]:
    """Ежедневные (10:00 МСК) и еженедельные (пн 10:00 МСК) дайджесты.

    P0-5: last_digest_at сдвигается ТОЛЬКО когда весь backlog доставлен;
    если вакансий больше лимита — приходит кнопка «Показать ещё N».
    """
    report = {"daily": 0, "weekly": 0, "leftover": 0}
    modes = (("daily", timedelta(hours=24)),)
    if weekly:
        modes += (("weekly", timedelta(days=7)),)
    for mode, window in modes:
        header = DIGEST_HEADER[mode]
        async with ctx.sessions() as s:
            due = await repo.digest_due_candidates(s, mode)
            for c in due:
                since = c.last_digest_at or (utcnow() - window)
                vacs, total = await repo.digest_vacancies(
                    s, c, since, ctx.cfg.digest_page_size)
                delivered = 0
                if vacs:
                    try:
                        await _send(ctx.bot, c.user_id,
                                    f"{header}\nПодходящих вакансий: {total}")
                        for v in vacs:
                            await send_vacancy_card(ctx.bot, s, c.user_id, v, c.user_id)
                            await repo.add_sent(s, c.user_id, v.id, mode)
                            delivered += 1
                            await asyncio.sleep(ctx.cfg.send_delay)
                        report[mode] += 1
                    except TelegramForbiddenError:
                        await repo.mark_blocked(s, c.user_id)
                    except Exception as e:  # noqa: BLE001
                        log.warning("Дайджест %s: чат %s пропущен: %s",
                                    mode, c.user_id, e)
                if delivered and total > delivered:
                    # есть ещё — дайджест не закрываем, остаток доберётся кнопкой
                    await _send(ctx.bot, c.user_id,
                                f"⏳ В дайджесте ещё {total - delivered} вакансий",
                                digest_more_kb(mode, total - delivered))
                    report["leftover"] += total - delivered
                else:
                    await repo.mark_digest_done(s, [c.user_id])
                await s.commit()
    return report


async def deliver_digest_page(ctx: Ctx, user_id: int, mode: str,
                              session: AsyncSession) -> tuple[int, int]:
    """Страница остатка дайджеста по кнопке «Показать ещё» (P0-5).

    Возвращает (доставлено, всего было в остатке). Выборка уже исключает
    отправленное (NOT EXISTS), поэтому offset не нужен: каждая доставленная
    карточка выпадает из следующей выборки. Окно берётся из last_digest_at —
    он сдвигается только когда всё доставлено.
    """
    cand = await repo.get_candidate(session, user_id)
    if cand is None:
        return 0, 0
    since = cand.last_digest_at or (utcnow() - timedelta(days=7))
    vacs, total = await repo.digest_vacancies(
        session, cand, since, ctx.cfg.digest_page_size)
    for v in vacs:
        await send_vacancy_card(ctx.bot, session, user_id, v, user_id)
        await repo.add_sent(session, user_id, v.id, mode)
        await asyncio.sleep(ctx.cfg.send_delay)
    return len(vacs), total


# ---------------------------------------------------------------- рассылка

async def broadcast_targets(s: AsyncSession, target: str) -> list[int]:
    if target == "cand":
        return list(await s.scalars(
            select(CandidateProfile.user_id).where(CandidateProfile.active.is_(True))))
    if target == "rec":
        return list(await s.scalars(
            select(RecruiterProfile.user_id).where(RecruiterProfile.active.is_(True))))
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
