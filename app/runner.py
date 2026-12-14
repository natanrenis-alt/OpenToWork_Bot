"""Сервис бота OpenToWork: два бота (основной + предложка) + планировщики.

Запуск: python -m app.runner

Потоки обслуживания (все — asyncio-задачи в одном процессе):
  · pump_moderation — каждые 20 с: pending-вакансии, не показанные админу,
    уходят карточками в предложку с кнопками «Одобрить / Отклонить»;
  · instant_loop — каждые INSTANT_TICK_SEC: пользователе-ориентированная
    мгновенная доставка одобренных вакансий (A3 — переживает рестарты,
    не зависит от клика админа, доохватывает новых кандидатов);
  · digests_tick — раз в минуту смотрит на часы: 10:00 МСК (07:00 UTC) —
    ежедневный дайджест, понедельник — еженедельный;
  · cleanup_tick — подстраховка уборки вакансий старше 3 недель
    (основная уборка — в воркере); окно «≥ 12:00 МСК и сегодня ещё не
    убирали» — переживает простой в сам двенадцатый час.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, html
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramUnauthorizedError,
)
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import ErrorEvent, Update
from sqlalchemy import select

from app import health, repo, texts
from app.adminbot import render_moderation_card, router as adminbot_router
from app.config import load_config, setup_logging
from app.db import init_db, make_engine, make_session_factory
from app.distribution import Ctx, instant_delivery_tick, run_digests
from app.fsm_storage import DbStorage
from app.gate import Gate
from app.handlers.admin import router as admin_router
from app.handlers.candidate import router as candidate_router
from app.handlers.common import (
    access_middleware, admin_stale_callback_middleware,
    group_source_edit_middleware, group_source_middleware,
    router as common_router, stale_callback_middleware,
)
from app.handlers.recruiter import router as recruiter_router
from app.keyboards import moderation_kb
from app.leader import POLLING_LOCK_KEY, Leader
from app.models import User, utcnow
from app.throttle import ThrottleMiddleware

log = logging.getLogger("otw.runner")

MODERATION_PUMP_SEC = 20
TICK_SEC = 60
PUMP_MAX_FAILS = 5
ADMIN_DOWN_LOG_SEC = 600  # «предложка недоступна» — не чаще раза в 10 минут
MSK = ZoneInfo("Europe/Moscow")
# v2.2 T3: ожидание polling-lock и сторож поллинга
POLLING_WAIT_SEC = 2          # пауза между попытками забрать polling-lock
POLLING_WAIT_LOG_SEC = 30     # лог «жду polling-lock» — не чаще раза в 30 с
POLLING_WATCHDOG_SEC = 10     # период проверки, что polling-lock ещё наш
# v2.7 T1: супервизор поллинга — пауза перезапуска после падения таски
# start_polling (409-война токенов, сетевые штормы)
POLLING_RESTART_SEC = 5.0     # первая пауза перезапуска
POLLING_RESTART_MAX_SEC = 60.0  # потолок нарастающей паузы
POLLING_STABLE_SEC = 120.0    # столько проработал без падений — пауза сброшена
# v2.2 T4: health-эндпоинт — петля старше LOOP_STALE_SEC = 503.
# v2.4 T1: механика (пульсы, /health, сервер на PORT) — в app/health.py,
# общий модуль с воркером; здесь — привязка к петлям бота (pump/tick/instant).
# LOOP_STALE_SEC/_LOOP_BEAT/_beat — те же объекты, что в app/health
# (тесты v2.2 ходят к ним через runner).
LOOP_STALE_SEC = health.LOOP_STALE_SEC
_LOOP_BEAT = health._LOOP_BEAT
_beat = health.beat
health_payload_for = health.payload

BOT_LOOPS = ("pump", "tick", "instant")

# счётчик неудач отправки по вакансии: после PUMP_MAX_FAILS снимаем с очереди
_PUMP_FAILS: dict[int, int] = {}
# троттлинг лога «админ не нажал /start» и имя бота предложки (для подсказки)
_ADMIN_DOWN_LAST_LOG: float | None = None
_ADMIN_BOT_USERNAME = ""


def _admin_unavailable(e: Exception) -> bool:
    """Чат модерации недоступен ЦЕЛИКОМ — это не ошибка конкретной карточки."""
    if isinstance(e, (TelegramForbiddenError, TelegramUnauthorizedError)):
        return True
    return isinstance(e, TelegramBadRequest) and "chat not found" in str(e).lower()


def _log_admin_down() -> None:
    """Один лог на ADMIN_DOWN_LOG_SEC, чтобы не заспамить журнал каждые 20 с."""
    global _ADMIN_DOWN_LAST_LOG
    now = time.monotonic()
    if (_ADMIN_DOWN_LAST_LOG is not None
            and now - _ADMIN_DOWN_LAST_LOG < ADMIN_DOWN_LOG_SEC):
        return
    _ADMIN_DOWN_LAST_LOG = now
    if _ADMIN_BOT_USERNAME:
        log.error("Предложка недоступна: админ должен нажать /start у @%s",
                  _ADMIN_BOT_USERNAME)
    else:
        log.error("Предложка недоступна: админ должен нажать /start у бота предложки")


def build_dispatcher(ctx: Ctx, gate: Gate, storage=None) -> Dispatcher:
    """Диспетчер основного бота. FSM — в БД (DbStorage): незавершённые анкеты
    переживают рестарт/деплой (тесты могут передать MemoryStorage).

    events_isolation: апдейты одного пользователя обрабатываются строго
    по очереди. start_polling запускает каждый апдейт отдельной задачей,
    и без изоляции два быстрых тапа одного человека шли параллельно —
    два хендлера могли одновременно писать в одну FSM-анкету и в БД
    (двойные вставки, перезапись шагов визарда)."""
    dp = Dispatcher(
        storage=storage if storage is not None else DbStorage(ctx.sessions),
        events_isolation=SimpleEventIsolation())
    dp["ctx"] = ctx
    dp["gate"] = gate
    # T3: антифлуд — outer-мидлварь регистрируется ДО access_middleware:
    # отброшенный апдейт не открывает сессию БД и не ходит в Telegram
    # (порядок регистрации outer-мидлварей = порядок выполнения)
    throttle = ThrottleMiddleware(ctx.cfg)
    for observer in (dp.message, dp.callback_query):
        observer.outer_middleware(throttle)
    # порядок: common (глобальные /start /menu /cancel + общие колбэки) →
    # админ → рекрутер → кандидат. Global-команды должны перехватывать
    # события ПОСРЕДИ визардов раньше стейтных хендлеров (P0-2).
    dp.include_router(common_router)
    dp.include_router(admin_router)
    dp.include_router(recruiter_router)
    dp.include_router(candidate_router)
    # v2.0 T1: устаревшие колбэки (InaccessibleMessage, 48 ч) — по спеке:
    # после throttle (v1.4 T3), до access_middleware — снаружи гейта и
    # верификации, без сессии БД
    dp.callback_query.outer_middleware(stale_callback_middleware)
    # v2.6 T2: чаты-источники (бот-участник; t.me/s чаты не отдаёт) —
    # ДО access_middleware: сообщения чата не проходят гейт/верификацию
    # и не должны попадать в пользовательские хендлеры (только личка);
    # правки сообщений — отдельный обсервер edited_message
    dp.message.outer_middleware(group_source_middleware)
    dp.edited_message.outer_middleware(group_source_edit_middleware)
    for observer in (dp.message, dp.callback_query):
        observer.outer_middleware(access_middleware)
    dp.errors.register(errors_handler)
    return dp


async def errors_handler(event: ErrorEvent, ctx: Ctx) -> bool:
    """Глобальный хвост: лог исключения + вежливый ответ пользователю.

    «message is not modified» — штатный ответ повторного эдита, игнорируем
    без лога и без алерта.

    F4: об инциденте узнаёт админ, а не только логи — троттлированный
    алерт в админ-чат (obs.alert_admin: не чаще раза в 10 минут, хвост
    трейсбека прикладывается). Алерт не роняет сам обработчик ошибок.
    """
    exception = event.exception
    if isinstance(exception, TelegramBadRequest) and \
            "message is not modified" in str(exception):
        return True
    log.exception("Необработанная ошибка апдейта")
    update = event.update
    try:
        from app import obs

        await obs.alert_admin(
            ctx.admin_bot, ctx.cfg.admin_chat_id, "бот",
            detail=_update_brief(update),
            tail=obs.traceback_tail(exception))
    except Exception:  # noqa: BLE001 — алерт не должен ронять error-хвост
        pass
    if not isinstance(update, Update):
        return True
    try:
        if update.callback_query:
            await update.callback_query.answer(texts.ERROR_HINT, show_alert=True)
        elif update.message:
            await update.message.answer(texts.ERROR_HINT)
    except Exception:  # noqa: BLE001 — чат мог закрыться, не роняем обработчик
        pass
    return True


def _update_brief(update) -> str:
    """Кратко об апдейте для алерта: тип события и юзер."""
    uid: int | None = None
    obj = update.message or update.callback_query or update.my_chat_member \
        if isinstance(update, Update) else None
    if obj is not None:
        uid = getattr(getattr(obj, "from_user", None), "id", None)
    kind = getattr(update, "event_type", "?") if isinstance(update, Update) \
        else "?"
    return f"{kind} от {uid}" if uid else str(kind)


# Роутеры модульные; при повторной сборке диспетчера (тесты) их надо
# отвязать от прежнего родителя, иначе include_router кидает RuntimeError.
_ROUTERS = (common_router, admin_router, recruiter_router, candidate_router,
            adminbot_router)


def _detach_routers() -> None:
    for r in _ROUTERS:
        r._parent_router = None  # noqa: SLF001 — намеренно, для тестов


def build_admin_dispatcher(ctx: Ctx) -> Dispatcher:
    """C4: FSM предложки — DbStorage (в БД): выбранные админом роли
    (mr_sel:*) переживают рестарт/деплой. MemoryStorage терял их. Ключи
    DbStorage включают bot_id — коллизий с основным ботом нет.
    Изоляция апдейтов — как у основного бота: быстрые двойные тапы админа
    («Одобрить» ×2) не должны выполняться параллельно."""
    dp = Dispatcher(storage=DbStorage(ctx.sessions),
                    events_isolation=SimpleEventIsolation())
    dp["ctx"] = ctx
    dp.include_router(adminbot_router)
    # v2.0 T1: первой внешней middleware на callback_query предложки —
    # карточка старше 48 ч недоступна навсегда, меню не открываем
    dp.callback_query.outer_middleware(admin_stale_callback_middleware)
    dp.errors.register(errors_handler)
    return dp


BOT_COMMANDS = (
    ("start", "Главное меню"),
    ("menu", "Меню"),
    ("vacancies", "Вакансии за неделю"),
    ("find", "Поиск вакансий по словам"),
    ("liked", "Понравившиеся вакансии"),
    ("subs", "Мои подписки на запросы"),
    ("profile", "Мой профиль"),
    ("post", "Разместить вакансию"),
    ("search", "Поиск кандидатов"),
    ("favorites", "Избранное"),
    ("myvacancies", "Мои вакансии"),
    ("privacy", "Что храним и кто видит данные"),
    ("help", "Справка"),
)


async def setup_bot_commands(bot: Bot) -> None:
    """Зарегистрировать команды в меню Telegram (P0-3: раньше не делалось)."""
    from aiogram.types import BotCommand

    await bot.set_my_commands(
        [BotCommand(command=c, description=d) for c, d in BOT_COMMANDS])


async def pump_once(ctx: Ctx) -> None:
    """Один проход насоса: pending-вакансии уходят карточками в предложку.

    Ошибки различаются: недоступность чата модерации целиком (Forbidden,
    chat not found) не карает карточки — проход просто прерывается, пока
    админ не нажмёт /start у бота предложки. Карточечные ошибки (текст,
    разметка) после PUMP_MAX_FAILS подряд снимают вакансию с очереди.
    """
    if not ctx.cfg.moderation_enabled:
        return
    async with ctx.sessions() as s:
        vacs = await repo.pending_unpushed(s, limit=10)
        for i, v in enumerate(vacs):
            if i:
                await asyncio.sleep(1.3)  # темп: один чат — не спринт
            # B6: username автора — для проверки «контакт ≠ автор» в карточке
            author = (await s.get(User, v.author_user_id)
                      if v.author_user_id else None)
            text = await render_moderation_card(v, author.username if author else "")
            try:
                await _send_admin_card(ctx, text, v)
            except Exception as e:  # noqa: BLE001 — не теряем остальные
                if _admin_unavailable(e):
                    await s.commit()  # фиксируем карточки, успевшие уйти
                    _log_admin_down()
                    return
                fails = _PUMP_FAILS.get(v.id, 0) + 1
                _PUMP_FAILS[v.id] = fails
                if fails >= PUMP_MAX_FAILS:
                    v.pushed_at = utcnow()
                    _PUMP_FAILS.pop(v.id, None)
                    log.error("Предложка: вакансия %s не ушла %d раз подряд — "
                              "снят с очереди (%s)", v.id, fails, e)
                else:
                    log.warning("Предложка: вакансия %s не ушла (%d/%d): %s",
                                v.id, fails, PUMP_MAX_FAILS, e)
                continue
            v.pushed_at = utcnow()
            _PUMP_FAILS.pop(v.id, None)
            # T7.2: коммит после КАЖДОЙ успешной карточки. Сессия держится
            # открытой во время sleep(1.3) между карточками — раньше падение
            # посреди прохода откатывало pushed_at уже отправленных карточек,
            # и вакансии уходили админу повторно.
            await s.commit()
        await s.commit()  # хвост: отметки фейлов/снятие с очереди


async def _is_leader(ctx: Ctx) -> bool:
    """v2.1 T7: этот экземпляр — лидер планировщиков?

    ctx.leader None (тесты, локальный SQLite) — всегда лидер; иначе
    спрашиваем advisory lock (при деплое на Railway старый и новый
    контейнеры работают одновременно — без лока оба крутили бы насос и
    тики, админ получал бы дубли карточек).
    """
    return ctx.leader is None or await ctx.leader.is_leader()


async def pump_moderation(ctx: Ctx) -> None:
    """Насос модерации: раз в MODERATION_PUMP_SEC пускает pump_once."""
    while True:
        _beat("pump")  # v2.2 T4: пульс петли — считаем и не-лидерские проходы
        # v2.1 T7: не-лидер не гоняет насос — ждёт своей обычной паузы
        if not await _is_leader(ctx):
            await asyncio.sleep(MODERATION_PUMP_SEC)
            continue
        try:
            await pump_once(ctx)
        except Exception:  # noqa: BLE001 — насос не умирает
            log.exception("Насос модерации споткнулся — продолжаю")
        await asyncio.sleep(MODERATION_PUMP_SEC)


async def _send_admin_card(ctx: Ctx, text: str, v) -> None:
    """Одна карточка админу с ожиданием флуд-контроля (до 3 попыток)."""
    from aiogram.exceptions import TelegramRetryAfter

    for attempt in range(3):
        try:
            await ctx.admin_bot.send_message(
                ctx.cfg.admin_chat_id, text, parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=moderation_kb(v.id))
            return
        except TelegramRetryAfter as e:
            log.warning("Флуд-контроль предложки: пауза %.0f c (попытка %d/3)",
                        e.retry_after, attempt + 1)
            await asyncio.sleep(e.retry_after + 1)
    raise RuntimeError("предложка: флуд-контроль не отпустил за 3 попытки")


def _msk_now() -> datetime:
    """Сейчас по Москве — единая точка для планировщика и антискрейпа.

    Отдельная функция, чтобы тесты могли подменить время (A7).
    """
    return datetime.now(MSK)


async def run_scheduler_tick(ctx: Ctx, *,
                             background_digests: bool = False) -> dict[str, int] | None:
    """Один тик планировщика. Состояние «последний день» — в БД (kv), не в памяти.

    P0-5: раньше last_digest_day держался в переменной — после рестарта
    дайджест уходил повторно, а если бот лежал в 10:00 МСК — пропускался.
    Теперь: «пора ли» = «сегодня ещё не запускали И время ≥ digest_hour»;
    маркер коммитится ДО рассылки, поэтому рестарт не задваивает дайджест,
    а поскольку окно у дайджеста — per-candidate (last_digest_at),
    упавшая рассылка не теряет вакансии.

    A7: час, дата и день недели берутся по Москве целиком — раньше час
    считался в МСК, а дата/weekday в UTC, и при DIGEST_HOUR_MSK < 3
    еженедельный дайджест уходил не в тот день.

    v1.3: еженедельный дайджест больше не привязан жёстко к дню недели:
    если бот лежал весь weekly_weekday, он догоняет в первый же
    следующий ежедневный запуск (маркер weekly_digest_last_day).

    v1.4 (блокировка тика): при background_digests=True рассылка дайджестов
    уходит в фоновую задачу, и минутный тик сразу идёт дальше — во время
    длинной рассылки (сотни чатов × send_delay) алерты «воркер не отвечает»/
    «канал отключён» и уборка продолжают приходить каждую минуту, а не
    замирают до конца рассылки. По умолчанию (тесты) — прежнее поведение:
    ждать рассылку и вернуть её отчёт.
    """
    now = _msk_now()
    today = now.strftime("%Y-%m-%d")
    report: dict[str, int] | None = None
    async with ctx.sessions() as s:
        # v2.0 T4: пульс бота — в начале каждого минутного тика; воркер по
        # нему понимает, жив ли бот-сервис (зеркально worker_heartbeat)
        await repo.kv_set(s, "bot_heartbeat",
                          datetime.now(timezone.utc).isoformat())
        await s.commit()
        # дайджесты: сегодня ещё не запускали и время уже ≥ digest_hour_msk
        if (now.hour >= ctx.cfg.digest_hour_msk
                and (await repo.kv_get(s, "digest_last_day")) != today):
            await repo.kv_set(s, "digest_last_day", today)
            # v1.3: догон еженедельного — scheduled это дата weekly_weekday
            # текущей недели (МСК); недельный прогон нужен, если после неё
            # его ещё не было (лежали в день запуска — дайджест не пропадает)
            scheduled = (now.date() - timedelta(
                days=(now.weekday() - ctx.cfg.weekly_weekday) % 7)).isoformat()
            last_weekly = await repo.kv_get(s, "weekly_digest_last_day") or ""
            weekly = last_weekly < scheduled
            await s.commit()  # маркеры раньше рассылки: рестарт не повторит её
            if background_digests:
                # v1.4: рассылка — фоновой задачей; маркер еженедельного
                # прогона она ставит сама по завершении (упавший повторится)
                _spawn_digests(ctx, weekly,
                               weekly_marker_day=today if weekly else None)
            else:
                report = await run_digests(ctx, weekly=weekly)
                if weekly:
                    # маркер после рассылки: упавший недельный прогон повторится
                    # (задвоений нет — окна per-candidate по last_digest_at)
                    await repo.kv_set(s, "weekly_digest_last_day", today)
                    await s.commit()
                log.info("Дайджесты (weekly=%s): %s", weekly, report)
        # страховочная уборка (основная — воркер) — раз в сутки.
        # v1.4: окно с догоном, как у дайджестов — «сегодня ещё не убирали И
        # уже ≥ 12:00 МСК»: бот, лежавший весь двенадцатый час (деплой,
        # рестарт Railway), догоняет уборку и уведомления о продлении
        # позже тем же днём, а не пропускает их до завтра.
        if now.hour >= 12 and (await repo.kv_get(s, "cleanup_last_day")) != today:
            await repo.kv_set(s, "cleanup_last_day", today)
            await s.commit()
            removed = await repo.delete_expired_vacancies(
                s, ctx.cfg.vacancy_ttl_days, tombstone_days=ctx.cfg.tombstone_days)
            # A8: FSM-записи старше недели — мусор от брошенных анкет
            stale_fsm = await repo.delete_stale_fsm(s, days=7)
            # v1.3: чистка kv — дневные счётчики (search:/rlike_n:, v2.0 T5:
            # ещё и capnote:), протухшие флаги
            kv_removed = await repo.cleanup_kv(s)
            await s.commit()
            if removed or stale_fsm or kv_removed:
                log.info("Уборка (бот): удалено %d старых вакансий, %d FSM-записей, %d kv-ключей",
                         removed, stale_fsm, kv_removed)
            # C1: авторам approved-вакансий, до TTL-удаления которых
            # осталось ≤ VACANCY_EXPIRY_WARN_DAYS дней, — предложение
            # продлить (один раз на вакансию, KV exp_warn:<id>)
            await _notify_expiring_vacancies(ctx, s)
        # E2: алерт об отключённых по здоровью каналах (не чаще раза)
        await _alert_disabled_channels(ctx, s)
        # C3: пульс воркера — давно не выходил на связь → алерт админу
        await _alert_worker_down(ctx, s)
    return report


# фоновая рассылка дайджестов: одна одновременно; следующая не
# запускается, пока предыдущая не закончилась (v1.4)
_DIGEST_TASK: asyncio.Task | None = None


def _spawn_digests(ctx: Ctx, weekly: bool,
                   weekly_marker_day: str | None = None) -> None:
    """Запустить рассылку дайджестов фоновой задачей (не блокирует тик).

    Предыдущая рассылка ещё идёт → новой не нужно (её контент и так
    актуален: окно per-candidate); маркер дня уже стоит, так что
    завтрашний тик запустит свежую. Ошибки ловим здесь же — иначе
    «Task exception was never retrieved» в журнале.

    weekly_marker_day (v1.3-семантика в фоне): маркер еженедельного
    прогона ставится ПОСЛЕ успешного завершения рассылки — упавший
    недельный прогон повторится (задвоений нет, окна per-candidate).
    """
    global _DIGEST_TASK
    if _DIGEST_TASK is not None and not _DIGEST_TASK.done():
        log.warning("Дайджесты: прошлая рассылка ещё идёт — новую не запускаю")
        return

    async def _job() -> dict[str, int]:
        try:
            report = await run_digests(ctx, weekly=weekly)
        except Exception:  # noqa: BLE001 — фоновая задача не умирает молча
            log.exception("Фоновая рассылка дайджестов упала")
            return {}
        if weekly_marker_day:
            try:
                async with ctx.sessions() as s:
                    await repo.kv_set(s, "weekly_digest_last_day",
                                      weekly_marker_day)
                    await s.commit()
            except Exception:  # noqa: BLE001 — маркер не критичен
                log.exception("Маркер еженедельного дайджеста не записан — "
                              "прогон повторится")
        return report

    _DIGEST_TASK = asyncio.create_task(_job())

    def _done(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is None:
            log.info("Дайджесты (фон): %s", task.result())

    _DIGEST_TASK.add_done_callback(_done)


async def _alert_disabled_channels(ctx: Ctx, s) -> None:
    """Каналы, отключённые воркером по здоровью (fail_count ≥ 96), о которых
    ещё не писали (kv-ключ chan_alerted:<name>) — одно сообщение админу."""
    from app.models import Channel

    rows = list(await s.scalars(select(Channel).where(Channel.enabled.is_(False))))
    alerted = False
    for ch in rows:
        if ch.fail_count < 96:
            continue  # отключён вручную, а не по здоровью
        key = f"chan_alerted:{ch.name}"
        if await repo.kv_get(s, key):
            continue
        await repo.kv_set(s, key, "1")
        alerted = True
        try:
            await ctx.admin_bot.send_message(
                ctx.cfg.admin_chat_id,
                texts.ALERT_CHANNEL_DISABLED.format(
                    # html.quote: имя канала и текст ошибки из Telegram — при
                    # parse_mode=HTML «<>&» ломали разметку алерта.
                    name=html.quote(ch.name), fails=ch.fail_count,
                    error=html.quote(ch.last_error or "—")),
                parse_mode="HTML")
        except Exception as e:  # noqa: BLE001 — алерт не должен ронять тик
            log.warning("Алерт о канале %s не ушёл: %s", ch.name, e)
    if alerted:
        await s.commit()  # kv-ключи живут дольше тика: алерт не повторяется


async def _notify_expiring_vacancies(ctx: Ctx, s) -> None:
    """C1: авторам approved-вакансий, до TTL-удаления которых осталось
    ≤ VACANCY_EXPIRY_WARN_DAYS дней — уведомление с кнопкой «Продлить»
    (если продления остались). Один раз на вакансию: KV exp_warn:<id>.

    v1.8 T7: флаг exp_warn ставится ПОСЛЕ успешной отправки. Раньше он
    писался до send_message, и при временной ошибке (сеть, flood) автор
    больше никогда не получал напоминание. Теперь: успех → флаг;
    TelegramForbiddenError → флаг (повторять бесполезно) + mark_blocked;
    любая другая ошибка → без флага, напоминание повторится на следующем
    суточном проходе."""
    from app.keyboards import _kb, cb

    vacs = await repo.expiring_recruiter_vacancies(
        s, ctx.cfg.vacancy_ttl_days, ctx.cfg.vacancy_expiry_warn_days)
    for v in vacs:
        key = f"exp_warn:{v.id}"
        if await repo.kv_get(s, key):
            continue
        kb = None
        if (v.extensions or 0) < ctx.cfg.vacancy_max_extensions:
            kb = _kb([[cb("🔄 Продлить", f"ext:{v.id}")]])
        try:
            await ctx.bot.send_message(
                v.author_user_id,
                texts.NOTIFY_VAC_EXPIRING.format(
                    # html.quote: название вакансии — пользовательский ввод.
                    title=html.quote((v.title or "")[:80])),
                reply_markup=kb, parse_mode="HTML")
        except TelegramForbiddenError:
            # автор заблокировал бота: доставить нельзя, повторять
            # бессмысленно — флаг ставим и отмечаем пользователя blocked
            await repo.kv_set(s, key, "1")
            await repo.mark_blocked(s, v.author_user_id)
            log.info("Напоминание об истечении: автор %s недоступен "
                     "(Forbidden)", v.author_user_id)
        except Exception as e:  # noqa: BLE001 — уведомление не критично
            # временная ошибка (сеть/flood): флаг НЕ ставим — повторим на
            # следующем суточном проходе
            log.debug("Уведомление об истечении не дошло: %s", e)
            continue
        else:
            await repo.kv_set(s, key, "1")
    await s.commit()


async def _alert_worker_down(ctx: Ctx, s) -> None:
    """C3: пульс воркера (KV worker_heartbeat) отсутствует или старше
    max(3 × WORKER_INTERVAL_MIN, 45) минут → алерт админу в предложку (не
    чаще раза в 6 часов, KV worker_alert_last)."""
    now_aware = datetime.now(timezone.utc)
    limit_min = max(3 * ctx.cfg.worker_interval_min, 45)

    def _parse(raw: str | None) -> datetime | None:
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt

    hb = _parse(await repo.kv_get(s, "worker_heartbeat"))
    if hb is None:
        stale_min = limit_min  # воркер ни разу не отметился — считаем «давно»
    else:
        stale_min = (now_aware - hb).total_seconds() / 60
        if stale_min < limit_min:
            return  # воркер жив
    last = _parse(await repo.kv_get(s, "worker_alert_last"))
    if last is not None and (now_aware - last) < timedelta(hours=6):
        return  # уже алертили меньше 6 часов назад
    await repo.kv_set(s, "worker_alert_last", now_aware.isoformat())
    try:
        await ctx.admin_bot.send_message(
            ctx.cfg.admin_chat_id,
            texts.ALERT_WORKER_DOWN.format(minutes=int(stale_min)))
    except Exception as e:  # noqa: BLE001 — алерт не должен ронять тик
        log.warning("Алерт о воркере не ушёл: %s", e)
    await s.commit()


async def schedulers_tick(ctx: Ctx) -> None:
    """Минутный тик: дайджесты по расписанию (фоном) + страховочная уборка.

    v1.4: рассылка дайджестов — в фоновой задаче, тик не стоит в очереди
    за ней: алерты здоровья (воркер/каналы) ходят каждую минуту даже во
    время длинной рассылки.
    """
    while True:
        _beat("tick")  # v2.2 T4: пульс петли — считаем и не-лидерские проходы
        # v2.1 T7: не-лидер не считает минуты
        if not await _is_leader(ctx):
            await asyncio.sleep(TICK_SEC)
            continue
        try:
            await run_scheduler_tick(ctx, background_digests=True)
        except Exception:  # noqa: BLE001
            log.exception("Тик планировщика споткнулся — продолжаю")
        await asyncio.sleep(TICK_SEC)


async def instant_loop(ctx: Ctx) -> None:
    """Цикл мгновенной доставки (A3): раз в INSTANT_TICK_SEC раздаёт
    одобренные вакансии кандидатам с frequency=instant."""
    while True:
        _beat("instant")  # v2.2 T4: пульс петли — считаем и не-лидерские проходы
        # v2.1 T7: не-лидер не доставляет — иначе дубли карточек
        if not await _is_leader(ctx):
            await asyncio.sleep(ctx.cfg.instant_tick_sec)
            continue
        try:
            await instant_delivery_tick(ctx)
        except Exception:  # noqa: BLE001 — цикл не умирает
            log.exception("Инстант-доставка споткнулась — продолжаю")
        await asyncio.sleep(ctx.cfg.instant_tick_sec)


def health_payload(now: float | None = None) -> tuple[int, dict]:
    """v2.2 T4: тело и статус ответа /health (петли бота pump/tick/instant).

    Возвращает (HTTP-статус, JSON-тело): возраст каждой петли в секундах
    с последней итерации. Любая петля старше LOOP_STALE_SEC (или ни разу
    не билась) — 503, иначе 200 со статусом ok. v2.4 T1: считает
    app/health.py — общий модуль с воркером.
    """
    return health_payload_for(BOT_LOOPS, now=now)


def _health_app():
    """Мини-приложение aiohttp: единственный маршрут GET /health."""
    from aiohttp import web

    async def handler(request: "web.Request") -> "web.Response":  # noqa: ANN401
        status, body = health_payload()
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_get("/health", handler)
    return app


async def start_health_server():
    """v2.2 T4: поднять GET /health на порту из переменной PORT.

    Порт задаёт Railway (он же направляет на него внешний трафик и
    healthcheck). PORT не задан (локальный запуск, тесты) — сервер не
    поднимаем, возвращаем None. Стартует ДО ожидания polling-lock из T3:
    healthcheck должен видеть живой процесс, пока тот ждёт своей очереди
    поллить Telegram. Возвращает AppRunner (для cleanup при остановке).
    """
    return await health.start_server(BOT_LOOPS)


async def acquire_polling_lock(leader: Leader,
                               stop_event: asyncio.Event) -> bool:
    """v2.2 T3: дождаться polling-lock (advisory lock 727003).

    При деплое на Railway старый и новый контейнеры одновременно делают
    getUpdates для обоих ботов — конфликт 409, шум в логах, потеря
    апдейтов. Поллинг стартует только после захвата лока: пока старый
    экземпляр держит его, ждём (пауза POLLING_WAIT_SEC, лог «жду» — не
    чаще раза в 30 с). SIGTERM/SIGINT прерывают ожидание — возвращаем
    False, main завершается штатно. На SQLite is_leader() всегда True.
    """
    last_log: float | None = None
    while not stop_event.is_set():
        if await leader.is_leader():
            log.info("Polling-lock получен — запускаю поллинг")
            return True
        now = time.monotonic()
        if last_log is None or now - last_log >= POLLING_WAIT_LOG_SEC:
            log.info("Жду, пока предыдущий экземпляр отпустит polling-lock")
            last_log = now
        await asyncio.sleep(POLLING_WAIT_SEC)
    return False


async def polling_watchdog(leader: Leader) -> None:
    """v2.2 T3: сторож polling-lock — лок потерян, сервис должен упасть.

    Раз в POLLING_WATCHDOG_SEC проверяет, что advisory lock 727003 ещё
    наш. Если лок забрали (другой экземпляр забрал через сбой нашего
    соединения), продолжать поллить нельзя — getUpdates двух процессов
    конфликтует. Возвращаемся: задача завершается, wait_services видит
    упавшую сервисную задачу и завершает main с кодом 1 — Railway
    перезапускает контейнер.
    """
    while True:
        await asyncio.sleep(POLLING_WATCHDOG_SEC)
        if not await leader.is_leader():
            log.error(
                "Polling-lock потерян (забрал другой экземпляр) — "
                "останавливаю сервис, чтобы не конфликтовать getUpdates")
            return


async def main() -> None:
    # v2.2 T1: тесты и код рассчитаны на Python 3.12 (на 3.11 pytest не
    # стартует) — падаем сразу с понятным сообщением, а не посреди бою
    if sys.version_info < (3, 12):
        raise SystemExit("Нужен Python 3.12+ (см. Dockerfile)")
    cfg = load_config()
    # v2.1 T2: уровень логов — из LOG_LEVEL (раньше basicConfig(level=INFO)
    # игнорировал его); формат ставится только если у root нет handlers
    setup_logging(cfg.log_level)
    # v2.1 T6: проверка значений при старте — весь список одним SystemExit
    errors = cfg.validate()
    if errors:
        raise SystemExit("Некорректная конфигурация:\n- " + "\n- ".join(errors))
    if not cfg.bot_token or not cfg.admin_bot_token:
        raise SystemExit("Нужны BOT_TOKEN и ADMIN_BOT_TOKEN (см. .env.example)")
    if not cfg.admin_ids:
        raise SystemExit(
            "Нужен ADMIN_IDS: список Telegram ID администраторов через запятую "
            "(например ADMIN_IDS=123456789). Без него не работают ни предложка, "
            "ни алерты модерации (см. .env.example)")
    # v2.1 T6: гейт включён, но каналы не заданы явно — предупреждение
    # (поведение прежнее: работают дефолтовые каналы подписки)
    if cfg.gate_enabled and not (os.getenv("GATE_CHANNEL")
                                 or os.getenv("GATE_CHAT")):
        log.warning("GATE_CHANNEL/GATE_CHAT не заданы — используются каналы "
                    "по умолчанию (@Gambleworkvac, @gambleworkchat)")

    engine = make_engine(cfg.database_url, pool_size=cfg.db_pool_size,
                         max_overflow=cfg.db_max_overflow)
    await init_db(engine)
    sessions = make_session_factory(engine)
    # v2.1 T7: лидер планировщиков (advisory lock); на SQLite — всегда True
    leader = Leader(engine)
    # v2.2 T3: отдельный лок поллинга (727003) — ровно один контейнер
    # делает getUpdates; планировщики живут под своим Leader (727002)
    polling_leader = Leader(engine, key=POLLING_LOCK_KEY)

    bot = Bot(cfg.bot_token,
              default=DefaultBotProperties(parse_mode="HTML"))
    admin_bot = Bot(cfg.admin_bot_token,
                    default=DefaultBotProperties(parse_mode="HTML"))
    # v1.9 T5: GATE_ENABLED=false — аварийный рубильник, гейт всегда пропускает
    gate = Gate(cfg.gate_channel, cfg.gate_chat, cfg.gate_cache_sec,
                neg_cache_sec=cfg.gate_neg_cache_sec,
                enabled=cfg.gate_enabled)
    # F2: гейт в Ctx — фоновой доставке (instant, дайджесты) он перепроверяет
    # подписку перед каждой отправкой: отписавшиеся больше не получают
    # карточки в фоне (клик-пути и так гейтятся middleware)
    ctx = Ctx(cfg=cfg, sessions=sessions, bot=bot, admin_bot=admin_bot,
              gate=gate, leader=leader)

    # A6: рассылки, «зависшие» в running из-за рестарта — помечаем и
    # сообщаем админу (иначе они навсегда остаются «идущими» в журнале)
    async with sessions() as s:
        interrupted = await repo.interrupt_broadcasts(s)
        await s.commit()
    for b in interrupted:
        with contextlib.suppress(Exception):
            await admin_bot.send_message(
                cfg.admin_chat_id,
                texts.ALERT_BROADCAST_INTERRUPTED.format(bid=b.id))

    dp = build_dispatcher(ctx, gate)
    adp = build_admin_dispatcher(ctx)

    me = await bot.me()
    log.info("Основной бот: @%s", me.username)
    ame = await admin_bot.me()
    log.info("Предложка: @%s", ame.username)
    global _ADMIN_BOT_USERNAME
    _ADMIN_BOT_USERNAME = ame.username or ""
    log.info("Админ-чат модерации: %s", cfg.admin_chat_id)
    await gate.self_check(bot)

    # проба пера: если админ не нажал /start у предложки, карточки модерации
    # не дойдут — предупредить сразу, а не ждать пяти неудач насоса.
    # v1.9 T7: вместо сообщения — chat action: каждый рестарт сервиса больше
    # не спамит админ-чат, а доступность чата проверяется так же (Forbidden/
    # «chat not found» ловятся теми же ветками)
    try:
        await admin_bot.send_chat_action(cfg.admin_chat_id, "typing")
        log.info("Предложка доступна")
    except TelegramForbiddenError:
        log.error("Админ-чат %s недоступен для предложки: нужно нажать /start "
                  "у @%s, иначе карточки модерации не будут доставляться",
                  cfg.admin_chat_id, _ADMIN_BOT_USERNAME or "бот предложки")
    except Exception as e:  # noqa: BLE001 — чат не готов, но сервис живём
        log.warning("Пробное сообщение в админ-чат не ушло: %s", e)

    await setup_bot_commands(bot)
    from aiogram.types import BotCommand

    await admin_bot.set_my_commands(
        [BotCommand(command="start", description="Очередь модерации")])

    # v2.2 T3: событие остановки и обработчики сигналов — ДО ожидания
    # polling-lock и старта планировщиков: SIGTERM во время ожидания
    # чужого лока должен прерывать процесс, а не ждать вечно. Сигналы
    # обрабатываем сами: у двух start_polling свои обработчики затирают
    # друг друга (выживает только последний).
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    # v2.2 T3: планировщики стартуют ДО получения polling-lock — они
    # ходят под своим Leader (727002): не-лидер ждёт, победитель работает
    pump = asyncio.create_task(pump_moderation(ctx))
    tick = asyncio.create_task(schedulers_tick(ctx))
    instant = asyncio.create_task(instant_loop(ctx))

    # v2.2 T4: health-сервер — до ожидания polling-lock: Railway healthcheck
    # должен видеть живой процесс, пока тот ждёт своей очереди поллить.
    # PORT не задан (локальный запуск, тесты) — сервер не поднимаем
    health = await start_health_server()

    pollings: list[asyncio.Task] = []
    watchdog: asyncio.Task | None = None
    stop_task: asyncio.Task | None = None
    exited = False
    try:
        # v2.2 T3: поллинг — только под polling-lock (727003): ждём, пока
        # старый контейнер отпустит лок; остановка без лока — штатный выход
        if not await acquire_polling_lock(polling_leader, stop):
            log.info("Остановка до получения polling-lock — выходим без поллинга")
            return
        watchdog = asyncio.create_task(polling_watchdog(polling_leader))
        # v2.7 T1: оба поллинга — под супервизором (см. _supervised_polling)
        pollings = [
            asyncio.create_task(
                _supervised_polling(dp, bot, name="основной бот", stop=stop)),
            asyncio.create_task(_supervised_polling(
                adp, admin_bot, name="предложка (admin bot)", stop=stop)),
        ]
        stop_task = asyncio.create_task(stop.wait())
        # умер один из поллингов (например, отозван токен) или сторож
        # потерял polling-lock — процесс должен упасть, чтобы Railway
        # перезапустил контейнер, а не молчал часами
        exited = await wait_services(
            [*pollings, pump, tick, instant, watchdog], stop_task)
    finally:
        for p in pollings:
            p.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*pollings)
        pump.cancel()
        tick.cancel()
        instant.cancel()
        if watchdog is not None:
            watchdog.cancel()
        if stop_task is not None:
            stop_task.cancel()
        # фоновая рассылка дайджестов тоже должна остановиться, иначе она
        # ударится в закрытые сессии ботов во время выключения
        if _DIGEST_TASK is not None and not _DIGEST_TASK.done():
            _DIGEST_TASK.cancel()
        for t in (*pollings, pump, tick, instant, stop_task):
            if t is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await t
        if watchdog is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await watchdog
        if _DIGEST_TASK is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await _DIGEST_TASK
        # v2.2 T4: health-сервер глушим до закрытия сессий ботов
        if health is not None:
            await health.cleanup()
        # v2.1 T7: отпустить advisory lock (unlock + invalidate), пока
        # движок жив — соединение не возвращается в пул с локом
        await ctx.leader.close()
        # v2.2 T3: polling-lock отпускаем тоже — до dispose движка:
        # старый контейнер отдал лок, новый сразу заберёт и начнёт поллить
        await polling_leader.close()
        await bot.session.close()
        await admin_bot.session.close()
        await engine.dispose()
        log.info("Остановлено чисто")
    if exited:
        sys.exit(1)


async def _supervised_polling(dp: Dispatcher, bot: Bot, *, name: str,
                              stop: asyncio.Event) -> None:
    """v2.7 T1: поллинг под супервизором — падение таски больше не хоронит
    предложку молча.

    Было: TelegramConflictError (второй стек поллит тот же токен) вылетал из
    start_polling. До v2.2 таска умирала, процесс продолжал жить без поллинга
    (restartPolicy Railway не срабатывал — «процесс же жив»), предложка
    молчала до ручного вмешательства. С v2.2 wait_services ронял весь
    процесс, но при затяжной войне токенов сгорал лимит рестартов Railway
    (10) — стек вставал насовсем.

    Теперь: любое падение поллинга — лог, нарастающая пауза
    (POLLING_RESTART_SEC → POLLING_RESTART_MAX_SEC) и перезапуск; после
    POLLING_STABLE_SEC устойчивой работы пауза сбрасывается (разовый сбой
    не оставляет «памятный» большой штраф). Выход — только по штатной
    остановке (stop) или отмене; CancelledError всегда пробрасывается.
    """
    delay = POLLING_RESTART_SEC
    while not stop.is_set():
        started = time.monotonic()
        try:
            await dp.start_polling(bot, handle_signals=False)
            return  # штатный выход start_polling при живом процессе не бывает
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — супервизор переживает всё
            log.error("Поллинг %s упал: %s — перезапуск через %.1f c",
                      name, e, delay)
        if time.monotonic() - started >= POLLING_STABLE_SEC:
            delay = POLLING_RESTART_SEC
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.sleep(delay)
        delay = min(delay * 2, POLLING_RESTART_MAX_SEC)


async def wait_services(tasks: list[asyncio.Task], stop_task: asyncio.Task) -> bool:
    """Ждёт первый завершившийся сервис. True — упала сервисная задача
    (не stop): логируем и просим перезапуск. False — штатная остановка."""
    done, _ = await asyncio.wait([*tasks, stop_task],
                                 return_when=asyncio.FIRST_COMPLETED)
    if stop_task in done:
        return False
    for t in done:
        if not t.cancelled() and t.exception() is not None:
            log.error("Сервисная задача %s упала: %s", t.get_name(), t.exception())
        else:
            log.error("Сервисная задача %s завершилась раньше времени", t.get_name())
    return True


if __name__ == "__main__":
    asyncio.run(main())
