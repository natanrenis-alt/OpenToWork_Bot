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
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import (
    TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter,
    TelegramServerError,
)
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from . import repo
from .cards import (_visible_len, candidate_card_caption, vacancy_card_html,
                    vacancy_match_hint)
from .config import Config
from .gate import Gate
from .keyboards import candidate_actions_kb, digest_more_kb, vacancy_full_kb
from .leader import Leader
from .models import (
    Broadcast, CandidateProfile, RecruiterProfile, User, Vacancy, utcnow,
)
from .repo import InstantCandidate
from . import texts

log = logging.getLogger("otw.dist")

# Telegram: подпись к медиа не длиннее 1024 символов
CAPTION_LIMIT = 1024


@dataclass
class Ctx:
    """Общий контекст сервисов бота (кладётся в dispatcher workflow data).

    gate — гейт подписки (F2): фоновой доставке (instant, дайджесты) он
    нужен, чтобы отписавшиеся перестали получать вакансии. None — проверка
    выключена (тесты).

    leader — v2.1 T7: лидерство планировщиков (advisory lock PostgreSQL).
    None — «всегда лидер»: тесты и локальный SQLite без лока.
    """

    cfg: Config
    sessions: async_sessionmaker[AsyncSession]
    bot: Bot
    admin_bot: Bot
    gate: Gate | None = None
    leader: Leader | None = None


async def gate_denies(ctx: Ctx, uid: int) -> bool:
    """F2: пользователь точно отписался от канала/чата?

    True — гейт вернул False: фоновой доставке (instant, дайджесты) карточки
    больше не уходят. None/ошибка проверки — доставляем как раньше
    (fail-open, v1.4): сбой Telegram API не «вычёркивает» подписанных.
    Клик-путям это не нужно — там гейт и так стоит в middleware."""
    if ctx.gate is None:
        return False
    try:
        verdict = await ctx.gate.check(ctx.bot, uid)
    except Exception as e:  # noqa: BLE001 — проверка недоступна, не блокируем
        log.debug("Гейт при доставке для %s недоступен: %s", uid, e)
        return False
    return verdict is False


async def _send(bot: Bot, chat_id: int, text: str, markup=None, silent: bool = False,
               protect: bool = False):
    """sendMessage с ожиданием флуд-контроля (3 попытки).

    v1.9 T3: protect=True — запрет пересылки/сохранения для данных,
    уходящих рекрутерам (карточки кандидатов)."""
    last: Exception | None = None
    for _attempt in range(3):
        try:
            return await bot.send_message(
                chat_id=chat_id, text=text, parse_mode="HTML",
                disable_web_page_preview=True, reply_markup=markup,
                disable_notification=silent, protect_content=protect)
        except TelegramRetryAfter as e:
            last = e
            await asyncio.sleep(e.retry_after + 1)
    raise last if last else RuntimeError("send: попытки исчерпаны")


async def send_vacancy_card(bot: Bot, s: AsyncSession, chat_id: int, v: Vacancy,
                            user_id: int, *, silent: bool = False,
                            match_hint: str | None = None):
    """Карточка вакансии с кнопками ❤️/🚩. Возвращает Message.

    v1.4: вакансии рекрутеров (author_user_id) получают кнопку
    «📨 Откликнуться» первым рядом. v2.5: match_hint — лента
    «🎯 Подошло вам: …» первой строкой (для мгновенной доставки)."""
    likes, liked = await vacancy_like_state(s, v.id, user_id)
    html = vacancy_card_html(v, likes, match_hint=match_hint)
    kb = vacancy_full_kb(v.contact_url, v.contact_kind, v.id, likes, liked,
                         can_apply=bool(v.author_user_id))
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

    v1.9 T3: выдача рекрутеру (self_view=False) уходит с запретом
    пересылки и сохранения (protect_content); свою карточку кандидат
    видит без ограничений."""
    likes, liked = await resume_like_state(s, c.user_id, viewer_id)
    await ensure_blobs(s, c, "photo_blob", "cv_blob")
    caption = candidate_card_caption(c, likes)
    has_cv = bool(c.cv_blob or c.cv_file_id)
    protect = not self_view
    # B4: контакт — актуальный username из Telegram, иначе tg://user?id=…
    # (ручной http-контакт профиля сохраняется как есть)
    contact_url = repo.candidate_contact_url(c, await s.get(User, c.user_id))
    kb = candidate_actions_kb(c.user_id, contact_url, likes, liked, has_cv,
                              self_view, has_video=bool(c.video_file_id))
    too_long = _visible_len(caption) > CAPTION_LIMIT
    if c.photo_file_id or c.photo_blob:
        if not too_long:
            if c.photo_file_id:
                return await bot.send_photo(chat_id, photo=c.photo_file_id,
                                            caption=caption, parse_mode="HTML",
                                            reply_markup=kb,
                                            protect_content=protect)
            from aiogram.types import BufferedInputFile
            photo = BufferedInputFile(c.photo_blob, filename="photo.jpg")
            msg = await bot.send_photo(chat_id, photo=photo, caption=caption,
                                       parse_mode="HTML", reply_markup=kb,
                                       protect_content=protect)
            c.photo_file_id = msg.photo[-1].file_id if msg.photo else ""
            return msg
        # подпись не влезает к медиа — фото отдельно, текст карточки следом
        if c.photo_file_id:
            await bot.send_photo(chat_id, photo=c.photo_file_id,
                                 protect_content=protect)
        else:
            from aiogram.types import BufferedInputFile
            msg = await bot.send_photo(
                chat_id, photo=BufferedInputFile(c.photo_blob, filename="photo.jpg"),
                protect_content=protect)
            c.photo_file_id = msg.photo[-1].file_id if msg.photo else ""
        return await _send(bot, chat_id, caption, kb, protect=protect)
    if c.video_file_id:
        if too_long:
            await bot.send_video(chat_id, video=c.video_file_id,
                                 protect_content=protect)
            return await _send(bot, chat_id, caption, kb, protect=protect)
        return await bot.send_video(chat_id, video=c.video_file_id,
                                    caption=caption, parse_mode="HTML",
                                    reply_markup=kb, protect_content=protect)
    return await _send(bot, chat_id, caption, kb, protect=protect)


async def send_cv(bot: Bot, s: AsyncSession, chat_id: int, c: CandidateProfile,
                  *, protect: bool = True):
    """CV кандидата документом (file_id — быстро; blob — надёжный запас).

    v1.9 T3: CV уходит рекрутеру с запретом пересылки/сохранения по
    умолчанию (protect_content)."""
    from aiogram.types import BufferedInputFile

    if c.cv_file_id:
        return await bot.send_document(chat_id, document=c.cv_file_id,
                                       protect_content=protect)
    await ensure_blobs(s, c, "cv_blob")
    if c.cv_blob:
        msg = await bot.send_document(
            chat_id, document=BufferedInputFile(c.cv_blob, filename=c.cv_file_name or "cv.pdf"),
            protect_content=protect)
        if msg.document:
            c.cv_file_id = msg.document.file_id or ""
        return msg
    await _send(bot, chat_id, texts.CV_EMPTY)
    return None


async def ensure_blobs(s: AsyncSession, c: CandidateProfile, *attrs: str) -> None:
    """Подгрузить deferred-колонки явно (фото/CV до CV_MAX_MB — v1.8 T9
    по умолчанию 5 МБ — больше не едут в память при любом запросе
    кандидатов; только тут, где они нужны)."""
    missing = [a for a in attrs if a not in c.__dict__]
    if missing:
        await s.refresh(c, attribute_names=missing)


# ---------------------------------------------------------------- мгновенная доставка

INSTANT_WINDOW_HOURS = 48  # окно «свежих» одобренных вакансий на тик

# счётчик неудач отправки на пару (user, vacancy): после 3 подряд карточка
# помечается via='failed' и больше не пробуется (B1)
_INSTANT_FAILS: dict[tuple[int, int], int] = {}
_INSTANT_MAX_FAILS = 3
# v2.1 T1: временные сбои Telegram — НЕ считаются неудачей отправки.
# Флуд-контроль (RetryAfter после 3 попыток в _send), обрывы сети, 5xx
# и таймауты проходят сами: три минуты такого сбоя не должны навсегда
# терять вакансию (раньше после 3 подряд писалось via='failed')
_TRANSIENT = (TelegramRetryAfter, TelegramNetworkError, TelegramServerError,
              asyncio.TimeoutError)
# батч-запросы лимитируем: не больше 500 user_id в IN (B1)
_USER_BATCH = 500


async def instant_delivery_tick(ctx: Ctx) -> int:
    """Пользователе-ориентированный цикл мгновенной доставки (A3).

    Бот раз в INSTANT_TICK_SEC обходит кандидатов с frequency=instant и
    раздаёт им всё одобренное за 48 часов, что ещё не отправлено. Лимиты —
    на пользователя: не больше INSTANT_MAX_PER_TICK карточек за тик и
    INSTANT_MAX_PER_DAY за сутки; остаток не теряется («Вакансии за
    неделю» + следующие тики).

    B1: уже-отправленное и дневные счётчики читаются БАТЧАМИ (по два
    запроса на пачку до 500 кандидатов, а не по два на каждого), свежие
    вакансии идут от новых к старым, а отправка идёт по схеме «сначала
    бронь в sent_vacancies, потом карточка» — упавший коммит больше не
    даёт дублей. Возвращает число доставленных карточек.

    v1.7 T1: гейт подписки проверяется ЛЕНИВО — не в цикле по кандидатам,
    а внутри _deliver_instant_to_user и только когда у пользователя
    реально есть что отправить. Раньше getChatMember дёргался для каждого
    instant-кандидата каждый тик (тысячи вызовов в минуту на большой базе
    и упор в лимиты Telegram); теперь кандидаты без подходящих/новых
    вакансий гейт не трогают вовсе.
    """
    async with ctx.sessions() as s:
        since = utcnow() - timedelta(hours=INSTANT_WINDOW_HOURS)
        recent = list(await s.scalars(
            select(Vacancy).where(
                Vacancy.status == "approved",
                Vacancy.approved_at >= since)
            .order_by(Vacancy.approved_at.desc())))
        if not recent:
            return 0
        candidates = await repo.candidates_for_instant(s)
    if not candidates:
        return 0
    vacancy_ids = [v.id for v in recent]
    sent_total = 0
    for i in range(0, len(candidates), _USER_BATCH):
        chunk = candidates[i:i + _USER_BATCH]
        uids = [c.user_id for c in chunk]
        async with ctx.sessions() as s:
            already = await repo.sent_map(s, uids, vacancy_ids)
            day_counts = await repo.instant_day_counts(
                s, uids, utcnow() - timedelta(hours=24))
        for c in chunk:
            try:
                sent = await _deliver_instant_to_user(
                    ctx, c, recent,
                    already.get(c.user_id, set()),
                    day_counts.get(c.user_id, 0))
            except TelegramForbiddenError:
                async with ctx.sessions() as s:
                    await repo.mark_blocked(s, c.user_id)
                    await s.commit()
                continue
            except TelegramRetryAfter as e:
                # v2.1 T1: флуд-контроль не отпустил — подождать и завершить
                # тик целиком (выход из цикла кандидатов и цикла чанков)
                log.warning("Инстант-доставка: флуд-контроль Telegram "
                            "(retry_after=%s c) — тик завершён", e.retry_after)
                await asyncio.sleep(min(e.retry_after + 1, 30))
                return sent_total
            except (TelegramNetworkError, TelegramServerError,
                    asyncio.TimeoutError) as e:
                # v2.1 T1: временный сбой сети/сервера — чат пропускается,
                # вакансия не теряется и доедет следующим тиком
                log.warning("Инстант-доставка: чат %s пропущен "
                            "(временный сбой): %s", c.user_id, e)
                continue
            except Exception as e:  # noqa: BLE001 — один чат не роняет тик
                log.warning("Инстант-доставка: чат %s пропущен: %s", c.user_id, e)
                continue
            sent_total += sent
            if sent:
                await asyncio.sleep(ctx.cfg.send_delay)
    # v2.2 T8: доставки по подпискам на поисковые запросы — после
    # основного цикла (ранний выход по флуд-контролю их пропускает —
    # догонит следующий тик)
    sent_total += await saved_search_tick(ctx, recent)
    if sent_total:
        log.info("Инстант-доставка: %d карточек за тик", sent_total)
    return sent_total


async def _send_booked(ctx: Ctx, uid: int, vacancies: list[Vacancy],
                      via: str,
                      hint_fn=None) -> int:
    """Бронь → отправка → обработка ошибок, один пользователь (v2.2 T8).

    Вынесено из _deliver_instant_to_user без изменения логики:
    перечитывание статуса, savepoint-бронь sent_vacancies (via), карточка,
    Forbidden/_TRANSIENT — откат брони и наверх, прочие ошибки — счётчик
    _INSTANT_FAILS и via='failed' после 3 подряд. Возвращает число
    доставленных карточек; используют и instant-доставка (via='instant'),
    и доставка по подпискам (via='search'). v2.5: hint_fn(v) — необязательная
    строка «почему эта карточка» (match_hint карточки).
    """
    sent = 0
    for v in vacancies:
        async with ctx.sessions() as s:
            # статус мог измениться между выборкой и отправкой (репорт,
            # автоскрытие, закрытие рекрутером) — перечитываем
            fresh = await repo.get_vacancy(s, v.id)
            if fresh is None or fresh.status != "approved":
                continue
            try:
                async with s.begin_nested():
                    await repo.add_sent(s, uid, v.id, via)
            except IntegrityError:
                continue  # дубль от гонки тиков — считаем доставленным
            try:
                hint = hint_fn(fresh) if hint_fn else None
                await send_vacancy_card(ctx.bot, s, uid, fresh, uid,
                                        match_hint=hint)
            except TelegramForbiddenError:
                await s.rollback()
                raise
            except _TRANSIENT:
                # v2.1 T1: временный сбой (флуд-контроль/сеть/5xx/таймаут) —
                # бронь откатывается, _INSTANT_FAILS не меняется: вакансия
                # будет доставлена следующим тиком, а не помечена failed
                await s.rollback()
                raise
            except Exception as e:  # noqa: BLE001 — карточка не роняет тик
                await s.rollback()
                fails = _INSTANT_FAILS.get((uid, v.id), 0) + 1
                if fails >= _INSTANT_MAX_FAILS:
                    _INSTANT_FAILS.pop((uid, v.id), None)
                    try:
                        async with s.begin_nested():
                            await repo.add_sent(s, uid, v.id, "failed")
                        await s.commit()
                    except IntegrityError:
                        await s.rollback()
                    log.error("Инстант: вакансия %s не доходит пользователю %s "
                              "после %d попыток — больше не пробуем (%s)",
                              v.id, uid, fails, e)
                else:
                    _INSTANT_FAILS[(uid, v.id)] = fails
                    log.warning("Инстант: карточка %s пользователю %s не дошла "
                                "(%d/%d): %s", v.id, uid, fails,
                                _INSTANT_MAX_FAILS, e)
                continue
            await s.commit()
            _INSTANT_FAILS.pop((uid, v.id), None)
        sent += 1
        await asyncio.sleep(ctx.cfg.send_delay)
    return sent


async def _deliver_instant_to_user(ctx: Ctx, cand: InstantCandidate,
                                   recent: list[Vacancy], already: set[int],
                                   day_sent: int) -> int:
    """Доставка одному кандидату: лимиты, перечитывание статуса, коммит на карточку.

    B1: «сначала бронь, потом отправка» — строка sent_vacancies вставляется
    в savepoint ДО отправки: упавший коммит не даёт дублей, а гонка двух
    тиков ловится IntegrityError. Неудачная отправка откатывает бронь и
    считается в _INSTANT_FAILS: после 3 подряд вакансия помечается
    via='failed' и больше не пробуется (битая разметка не блокирует
    остальные вакансии пользователя).

    v1.7 T1: гейт подписки (F2) проверяется здесь — после того как стало
    ясно, что пользователю ЕСТЬ что доставить (matched/todo непусты и
    лимиты не всё съели). Отписавшийся по-прежнему не получает карточки,
    но лишних getChatMember на каждом тике больше нет.

    v2.2 T8: внутренний цикл «бронь → отправка → ошибки» вынесен в
    _send_booked (его использует и доставка по подпискам).
    """
    uid = cand.user_id
    matched = [v for v in recent if repo.candidate_matches(cand, v)]
    if not matched:
        return 0
    todo = [v for v in matched if v.id not in already]
    day_left = max(0, ctx.cfg.instant_max_per_day - day_sent)
    todo = todo[:min(ctx.cfg.instant_max_per_tick, day_left)]
    # v2.0 T5: дневной лимит достигнут и остались ещё подходящие — одна
    # заметка в день (kv capnote:<uid>:<дата МСК>). ДО ранних выходов
    # (пустой todo / гейт F2): при достигнутом лимите day_left=0 и todo
    # всегда пуст, sent этого тика 0 — остаток здесь точен; случай
    # «дошёл до лимита ЗА этот тик» догоняет блок после цикла.
    if day_sent >= ctx.cfg.instant_max_per_day:
        remaining = sum(1 for v in matched if v.id not in already)
        if remaining > 0:
            await _maybe_cap_note(ctx, uid, day_sent, remaining)
    if not todo:
        return 0
    if await gate_denies(ctx, uid):
        return 0  # F2: отписался от канала/чата — карточки не шлём
    sent = await _send_booked(
        ctx, uid, todo, "instant",
        hint_fn=lambda v: vacancy_match_hint(cand, v))
    day_sent += sent
    # v2.0 T5: дневной лимит достигнут и остались ещё подходящие — одна
    # заметка в день (kv capnote:<uid>:<дата МСК>) со входом в ленту недели
    remaining = sum(1 for v in matched if v.id not in already) - sent
    if day_sent >= ctx.cfg.instant_max_per_day and remaining > 0:
        await _maybe_cap_note(ctx, uid, day_sent, remaining)
    return sent


async def saved_search_tick(ctx: Ctx, recent: list[Vacancy]) -> int:
    """v2.2 T8: доставка по подпискам на поисковые запросы.

    Для пользователей с подписками (активный профиль кандидата, не
    blocked/banned): вакансии из recent, в которых ВСЕ слова запроса
    входят (подстрока, нижний регистр) в title + company + description,
    ещё не отправленные (sent_map — включая доставки по профилю) и в
    рамках общего дневного лимита INSTANT_MAX_PER_DAY и разового
    INSTANT_MAX_PER_TICK. Перед отправкой — гейт подписки (F2).
    Отправка через _send_booked(via='search'); повторный тик не дублирует
    (бронь в sent_vacancies). Вызывается в конце instant_delivery_tick.
    """
    if not recent:
        return 0
    async with ctx.sessions() as s:
        subs = await repo.saved_search_subscribers(s)
    if not subs:
        return 0
    queries: dict[int, list[list[str]]] = {}
    for uid, query in subs:
        words = (query or "").split()
        if words:
            queries.setdefault(uid, []).append(words)
    if not queries:
        return 0
    # haystack по каждой вакансии считается один раз
    hays = {v.id: f"{v.title} {v.company} {v.description}".lower()
            for v in recent}
    vacancy_ids = list(hays)
    sent_total = 0
    uids = list(queries)
    for i in range(0, len(uids), _USER_BATCH):
        chunk = uids[i:i + _USER_BATCH]
        async with ctx.sessions() as s:
            already = await repo.sent_map(s, chunk, vacancy_ids)
            day_counts = await repo.instant_day_counts(
                s, chunk, utcnow() - timedelta(hours=24))
        for uid in chunk:
            matched = [v for v in recent
                       if any(all(w in hays[v.id] for w in words)
                              for words in queries[uid])]
            todo = [v for v in matched if v.id not in already.get(uid, set())]
            day_left = max(0, ctx.cfg.instant_max_per_day
                           - day_counts.get(uid, 0))
            todo = todo[:min(ctx.cfg.instant_max_per_tick, day_left)]
            if not todo:
                continue
            if await gate_denies(ctx, uid):
                continue

            def hint(v: Vacancy, _uid=uid) -> str:
                """v2.5: по какой из подписок пользователя пришла карточка."""
                for words in queries[_uid]:
                    if all(w in hays[v.id] for w in words):
                        return f"🔔 По вашей подписке «{' '.join(words)}»"
                return "🔔 По вашей подписке"

            try:
                sent = await _send_booked(ctx, uid, todo, "search",
                                          hint_fn=hint)
            except TelegramForbiddenError:
                async with ctx.sessions() as s:
                    await repo.mark_blocked(s, uid)
                    await s.commit()
                continue
            except TelegramRetryAfter as e:
                log.warning("Подписки: флуд-контроль Telegram "
                            "(retry_after=%s c) — тик завершён", e.retry_after)
                await asyncio.sleep(min(e.retry_after + 1, 30))
                return sent_total
            except (TelegramNetworkError, TelegramServerError,
                    asyncio.TimeoutError) as e:
                log.warning("Подписки: чат %s пропущен (временный сбой): %s",
                            uid, e)
                continue
            except Exception as e:  # noqa: BLE001 — один чат не роняет тик
                log.warning("Подписки: чат %s пропущен: %s", uid, e)
                continue
            sent_total += sent
            if sent:
                await asyncio.sleep(ctx.cfg.send_delay)
    if sent_total:
        log.info("Подписки: доставлено %d карточек за тик", sent_total)
    return sent_total


# v2.0 T5: дата МСК в ключе заметки — как у дневных счётчиков поиска (D5)
_MSK = ZoneInfo("Europe/Moscow")


async def _maybe_cap_note(ctx: Ctx, uid: int, day_sent: int,
                          remaining: int) -> None:
    """v2.0 T5: одно сообщение в день о достигнутом дневном лимите.

    Условия вызова проверены в _deliver_instant_to_user; здесь — троттлинг
    по kv capnote:<uid>:<дата МСК>: отметились → в этот день больше не
    пишем. Кнопка «Вакансии за неделю» — существующий callback_data
    (vac:0, из главного меню) — новых не заводим. Ошибки отправки не
    роняют тик — log.warning."""
    from .keyboards import _kb, cb

    key = f"capnote:{uid}:{datetime.now(_MSK).strftime('%Y-%m-%d')}"
    async with ctx.sessions() as s:
        if await repo.kv_get(s, key):
            return
        try:
            await _send(
                ctx.bot, uid,
                texts.INSTANT_CAP_NOTICE.format(
                    day_sent=day_sent, remaining=remaining),
                _kb([[cb("🔎 Вакансии за неделю", "vac:0")]]),
                silent=True)
        except Exception as e:  # noqa: BLE001 — заметка не должна ронять тик
            log.warning("v2.0 T5: заметка о лимите не дошла пользователю %s: %s",
                        uid, e)
        await repo.kv_set(s, key, "1")
        await s.commit()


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
            # v1.7 T4: лёгкая выборка — только user_id (профили с about
            # до 4000 символов не грузятся), окно периода фильтруется в SQL
            due = await repo.digest_due_user_ids(s, mode)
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
        if await gate_denies(ctx, uid):
            return  # F2: отписался — окно дайджеста НЕ закрываем: подпишется,
            #  доберёт недоставленное (last_digest_at не двигается)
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
