"""Воркер OpenToWork: парсинг ТГ-каналов + hirify + чаты-источники + уборка.

Отдельный сервис (второй контейнер Railway): читает t.me и hirify,
пишет в общую БД. Бот-сервис забирает из очереди `pending` и показывает
админу в предложке.

C3: в конце каждого прохода воркер оставляет пульс — KV worker_heartbeat
(ISO UTC) и worker_last_stats (JSON: вставлено по каналам/hirify/чатам,
пропущено). Бот по ним понимает, жив ли воркер, и алертит админа.

Запуск: python -m worker.main
"""
from __future__ import annotations

import asyncio
import collections
import json
import logging
import signal
import sys
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app import health as _health
from app import repo
from app.config import Config, load_config, setup_logging
from app.db import init_db, make_engine, make_session_factory
from app.group_sources import ingest_group_message
from app.obs import alert_admin, traceback_tail
from app.parsing import is_allowed_language
from app.scam import SCAM_BLOCK_SCORE, SCAM_FLAG_SCORE, scam_check
from app.textparse import (
    CLOSED_MARKERS as CLOSED_MARKERS,  # noqa: F401 — переэкспорт (тесты F3)
    looks_like_vacancy, parse_vacancy_text, post_is_closed,
)
from app.tg_channels import ChannelClient, ChannelTransientError
from app.tg_groups import GroupWebReader
from worker.hirify import (
    Card, HirifyClient, HirifyError, HirifyNoFreeContacts,
    HirifySessionExpired, card_to_parsed, worth_taking,
)

log = logging.getLogger("otw.worker")

# v2.4 T2: пульс прохода воркера для GET /health (модуль app/health,
# общий с ботом). Петля одна — «pass»: бит пишется на старте каждой
# стадии, в каждом канале/фиде и в паузе между проходами; 503 = проход
# застрял дольше LOOP_STALE_SEC (зависание одного HTTP-запроса/БД).
WORKER_LOOP = "pass"
HEALTH_BEAT_SEC = 30          # пульс живёт и в паузе между проходами


def _beat() -> None:
    """Отметить, что проход воркера жив (для /health)."""
    _health.beat(WORKER_LOOP)

# F3: маркеры «вакансия закрыта» и post_is_closed — живут в app/textparse.py
# (ими же пользуется бот для правок сообщений чатов-источников); импорт
# наверху сохраняет старые пути worker.main.CLOSED_MARKERS (тесты F3).


# Разделы каталога hirify → параметры публичного GET /api/vacancies
HIRIFY_FEED_PARAMS = {
    "remote": "work_format=remote",
    "crypto": "search=crypto",
    "global": "worldwide_remote=true",
    "all": "",
}


def _parse_iso(raw: str) -> datetime | None:
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


class Worker:
    def __init__(self, cfg: Config, channel_pause: float = 2.0) -> None:
        self.cfg = cfg
        self.engine = make_engine(cfg.database_url,
                                  pool_size=cfg.db_pool_size,
                                  max_overflow=cfg.db_max_overflow)
        self.sessions = make_session_factory(self.engine)
        self.channels = ChannelClient()
        self.channel_pause = channel_pause
        self._last_cleanup: datetime | None = None
        self._hirify: HirifyClient | None = None
        # F4: бот для инцидент-алертов поднимается лениво при первом падении
        # (обычный Bot — просто HTTP-клиент, с поллингом не конфликтует)
        self._alert_bot = None
        # v1.7 T2: счётчик «ядовитых» постов/карточек/каналов прохода —
        # исключения больше не валит стадию, но должны быть видны в пульсе
        # и админ-статистике; сбрасывается в начале каждого run_once
        self._pass_errors = 0
        # v1.7 T2: сколько проходов подряд карточка hirify падает с
        # неожидаемым исключением; после 3 — надгробие (иначе «ядовитая»
        # карточка повторяется каждые 15 минут вечно)
        self._card_fails: dict[int, int] = {}
        # v1.8 T5: причины пропуска постов каналов за последний проход —
        # в пульс (worker_last_stats.reasons) и админ-статистику; сбрасывается
        # в начале run_once, заполняется channels_pass
        self._pass_reasons: dict[str, int] = {}
        # v1.7 T6: корректная остановка по SIGTERM/SIGINT (Railway шлёт
        # SIGTERM при деплое): текущий проход доходит до конца итерации
        # канала/карточки (всё обработанное уже закоммичено — это штатно),
        # затем цикл завершается
        self._stop = asyncio.Event()
        # v2.6 T3: чаты-источники — анонимные читатели embed-виджетов и
        # адаптивные окна скана (в пределах процесса; курсор — в KV БД)
        self._group_readers: dict[str, GroupWebReader] = {}
        self._group_windows: dict[str, int] = {}

    def request_stop(self) -> None:
        """v1.7 T6: попросить воркер завершиться после текущей итерации
        (обработанное уже закоммичено — потери данных нет)."""
        self._stop.set()

    async def start(self) -> None:
        _beat()  # v2.4 T2: /health сразу 200, ещё до init_db
        await init_db(self.engine)
        await self._write_heartbeat(
            {"channels": 0, "hirify": 0, "groups": 0, "skipped": 0,
             "errors": 0, "reasons": {}})
        log.info("Воркер запущен: интервал %d мин, TTL вакансий %d дней",
                 self.cfg.worker_interval_min, self.cfg.vacancy_ttl_days)
        # v1.7 T6: вместо asyncio.sleep — wait на событии остановки:
        # SIGTERM/SIGINT (main() регистрирует request_stop) будит паузу
        # мгновенно, процесс не обрывается посреди прохода
        while not self._stop.is_set():
            _beat()  # v2.4 T2: пульс — в начале КАЖДОГО прохода
            try:
                await self.run_once()
            except Exception as e:  # noqa: BLE001 — воркер не умирает от прохода
                log.exception("Проход воркера упал — продолжаю по расписанию")
                await self._alert("воркер · run_once", tail=traceback_tail(e))
            await self._wait_interval()
        log.info("Воркер останавливается по запросу (SIGTERM/SIGINT)")

    async def _wait_interval(self) -> None:
        """Пауза до следующего прохода — чанками по HEALTH_BEAT_SEC.

        v1.7 T6: событие остановки будит мгновенно (SIGTERM при деплое).
        v2.4 T2: пульс пишется и в паузе — интервал 15 мин не должен
        выглядеть «зависанием» в GET /health.
        """
        remaining = self.cfg.worker_interval_min * 60
        while remaining > 0 and not self._stop.is_set():
            chunk = min(HEALTH_BEAT_SEC, remaining)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=chunk)
                return  # остановка — выходим сразу
            except asyncio.TimeoutError:
                pass
            _beat()
            remaining -= chunk

    async def stop(self) -> None:
        await self.channels.close()
        if self._hirify:
            await self._hirify.close()
        if self._alert_bot is not None:
            await self._alert_bot.session.close()
        await self.engine.dispose()

    async def _alert(self, category: str, detail: str = "",
                     tail: str = "") -> None:
        """F4: инцидент-алерт админу (троттлинг — в obs.alert_admin).

        Воркер сам не ловит исключения отправки: алерт не должен ронять
        стадии. Токен предложки — тот же канал, которым бегут алерты бота."""
        if self._alert_bot is None:
            from aiogram import Bot
            from aiogram.client.default import DefaultBotProperties

            self._alert_bot = Bot(
                self.cfg.admin_bot_token,
                default=DefaultBotProperties(parse_mode="HTML"))
        await alert_admin(self._alert_bot, self.cfg.admin_chat_id,
                          category, detail=detail, tail=tail)

    async def _write_heartbeat(self, stats: dict) -> None:
        """C3: пульс воркера — KV worker_heartbeat + worker_last_stats.

        v1.8 T5: в JSON добавлены причины пропуска постов (reasons),
        поэтому kv.value расширен до 512 символов."""
        async with self.sessions() as s:
            await repo.kv_set(s, "worker_heartbeat",
                              datetime.now(timezone.utc).isoformat())
            await repo.kv_set(s, "worker_last_stats",
                              json.dumps(stats, ensure_ascii=False))
            await s.commit()

    async def _check_bot_alive(self) -> None:
        """v2.0 T4: жив ли бот (зеркально C3, где бот проверяет воркера).

        Тик планировщика бота пишет KV bot_heartbeat каждую минуту. Ключа
        нет — бот ещё ни разу не тикнул, не алертим; возраст > BOT_DOWN_MIN
        минут — алерт не чаще раза в 6 часов (KV bot_down_alerted_at).
        Исключения гасим с log.warning — проверка не должна ронять проход."""
        try:
            async with self.sessions() as s:
                raw = await repo.kv_get(s, "bot_heartbeat")
                if not raw:
                    return
                hb = _parse_iso(raw)
                if hb is None:
                    return
                stale_min = (datetime.now(timezone.utc)
                             - hb).total_seconds() / 60
                if stale_min <= self.cfg.bot_down_min:
                    return
                last = _parse_iso(
                    await repo.kv_get(s, "bot_down_alerted_at") or "")
                if last is not None and (datetime.now(timezone.utc) - last) \
                        < timedelta(hours=6):
                    return
                await repo.kv_set(
                    s, "bot_down_alerted_at",
                    datetime.now(timezone.utc).isoformat())
                await s.commit()
            # v2.0 T4: алерт — через существующий F4-механизм воркера
            # (троттлинг по категории в obs.alert_admin, уходит в админ-чат)
            await self._alert(
                "бот не выходит на связь",
                detail=f"последний тик {int(stale_min)} мин назад")
        except Exception as e:  # noqa: BLE001 — проверка не должна ронять проход
            log.warning("v2.0 T4: проверка бота не удалась: %s", e)

    # ------------------------------------------------------------ проходы

    async def run_once(self) -> dict[str, int]:
        """Один проход. Стадии изолированы: сбой hirify не откатывает каналы.

        Раньше одна сессия и один commit в конце: исключение hirify_pass
        (httpx, БД) откатывало и channels_pass с курсорами — сбой повторялся
        каждый проход, и вакансии из каналов не сохранялись вовсе. Теперь на
        каждую стадию своя сессия со своим commit сразу после неё.

        C3: возвращает статистику прохода и пишет её в пульс (KV).

        v1.7 T2: в статистике и пульсе появился ключ errors — сколько
        «ядовитых» постов/карточек/каналов упало с исключением за проход
        (сами исключения изолированы и проход не роняют; счётчик — чтобы
        деградацию было видно в админ-статистике, а не только в логах).

        v1.8 T5: в статистике и пульсе появился ключ reasons — ПОЧЕМУ
        канальные посты отсеялись (old/not_vacancy/lang/scam/no_contact/
        dup/error), чтобы админ мог настраивать фильтры, а не гадать,
        куда девается контент.

        Замечание: channels_pass (E1) и hirify_pass (v1.4) сами коммитят
        по мере обработки (канал/карточка) — финальный commit здесь просто
        закрывает хвост.
        """
        self._pass_errors = 0
        self._pass_reasons = {}
        stats: dict = {"channels": 0, "hirify": 0, "groups": 0,
                       "skipped": 0, "errors": 0}
        stages: list[tuple[str, object]] = [("channels_pass", self.channels_pass)]
        if self.cfg.hirify_enabled and (self.cfg.hirify_cookie or self.cfg.hirify_password):
            stages.append(("hirify_pass", self.hirify_pass))
        stages.append(("groups_pass", self.groups_pass))
        stages.append(("cleanup_pass", self.cleanup_pass))
        for name, stage in stages:
            _beat()  # v2.4 T2: пульс — на старте каждой стадии
            async with self.sessions() as s:
                try:
                    res = await stage(s)
                    await s.commit()
                    if isinstance(res, tuple) and len(res) == 2:
                        stage_key = {
                            "channels_pass": "channels",
                            "hirify_pass": "hirify",
                            "groups_pass": "groups",
                        }.get(name)
                        if stage_key:
                            stats[stage_key] += int(res[0] or 0)
                            stats["skipped"] += int(res[1] or 0)
                except Exception as e:  # noqa: BLE001 — стадия не тянет остальные
                    log.exception("Стадия %s упала — остальные идут как обычно", name)
                    await s.rollback()
                    # F4: админ узнаёт о падении стадии сразу, а не из логов
                    await self._alert(
                        f"воркер · {name}",
                        tail=traceback_tail(e))
        stats["errors"] = self._pass_errors
        # v1.8 T5: причины пропусков канальных постов последнего прохода
        stats["reasons"] = dict(self._pass_reasons)
        await self._write_heartbeat(stats)
        # v2.0 T4: сразу после пульса воркера — проверка бота
        await self._check_bot_alive()
        return stats

    # порог неудач подряд (≈ сутки при интервале 15 минут), после которого
    # канал выключается (E2)
    CHANNEL_MAX_FAILS = 96

    async def channels_pass(self, s: AsyncSession) -> tuple[int, int]:
        """Новые посты включённых каналов → pending-вакансии с контактами.

        Возвращает (вставлено, пропущено) — идёт в пульс воркера (C3).

        E1: после КАЖДОГО канала — commit (вместе с курсором): падение на
        пятом канале больше не откатывает четыре обработанных.
        E2: здоровье — успешное чтение страницы с постами сбрасывает счётчик
        неудач (fail_count=0, last_ok_at), исключение или пустая страница
        увеличивает его и пишет last_error; при 96 неудачах подряд канал
        выключается (алерт админу — в тике планировщика бота).
        v1.2: HTTP 429/5xx от t.me/s — ChannelTransientError: «тихий час»,
        счётчик смерти НЕ растёт (раньше троттлинг Telegram за сутки
        отключал здоровый канал); догон истории — пагинацией ?before=
        до CHANNEL_MAX_PAGES страниц за проход.
        Первый проход нового канала (last_post_id == 0) — только курсор:
        без залпа старых постов в модерацию.
        """
        fresh_border = datetime.now(timezone.utc) - timedelta(days=self.cfg.channel_fresh_days)
        all_channels = await repo.list_channels(s)
        # v1.5: блок-лист подписей — по ВСЕМ каналам таблицы, включая
        # выключенные: пост читается из включённого канала, но промо-футер
        # в нём может вести на любой другой — в том числе отключённый
        # админом (раньше такой футер становился «контактом рекрутера»)
        channel_names = frozenset(ch.name.lower() for ch in all_channels)
        channels = [ch for ch in all_channels if ch.enabled]
        inserted_total = skipped_total = 0
        # v1.8 T5: причины пропуска постов — в пульс и админ-статистику:
        # админ видит, ЧТО отсекает контент (старьё/не вакансия/язык/скам/
        # нет контакта/дубль/ошибка), и может настраивать фильтры
        reasons: collections.Counter[str] = collections.Counter()
        # v2.0 T6: кэш доверия и «уже логировали» за проход — по одному
        # чтению истории решений на канал с новыми постами
        trust_cache: dict[str, bool] = {}
        trust_logged: set[str] = set()
        for ch in channels:
            # v2.4 T2: пульс — в каждом канале (первый проход по 20+ каналам
            # с пагинацией длится минуты и не должен давать 503)
            _beat()
            # v1.7 T6: остановка по SIGTERM/SIGINT — текущий канал уже
            # обрабатывается, следующие пропускаем (обработанное закоммичено)
            if self._stop.is_set():
                break
            is_first_read = not ch.last_post_id
            try:
                posts = await self.channels.fetch_posts(
                    ch.name, before=ch.last_post_id or None,
                    max_pages=(1 if is_first_read else self.cfg.channel_max_pages),
                    page_pause=max(self.channel_pause, 1.0))
            except ChannelTransientError as e:
                # троттлинг Telegram — НЕ нездоровье канала: пропускаем
                # этот проход, счётчик смерти не растёт (v1.2)
                log.warning("Канал %s: тг душит t.me/s (%s) — тихий час", ch.name, e)
                if self.channel_pause:
                    await asyncio.sleep(self.channel_pause * 3)
                continue
            except Exception as e:  # noqa: BLE001
                log.warning("Канал %s не прочитан: %s", ch.name, e)
                await repo.channel_fail(s, ch.name, str(e),
                                        max_fails=self.CHANNEL_MAX_FAILS)
                await s.commit()
                continue
            if not posts:
                # пустая страница — тоже нездоровье (канал исчез/удалён)
                await repo.channel_fail(s, ch.name, "пустая страница",
                                        max_fails=self.CHANNEL_MAX_FAILS)
                await s.commit()
                if self.channel_pause:
                    await asyncio.sleep(self.channel_pause)
                continue
            inserted = 0
            # v1.7 T2: тело обработки канала ПОСЛЕ успешного fetch — в
            # try/except: сбой (БД, парсинг) роняет только этот канал, а не
            # весь проход; это НЕ нездоровье канала — channel_fail не зовём
            # (посты попробуются снова), но админу алертим. Каналы после
            # него (список по алфавиту) обрабатываются как обычно.
            try:
                await repo.channel_ok(s, ch.name)
                if is_first_read:
                    # v1.2: первое чтение — подписываемся «на будущее»: курсор в
                    # максимум страницы, старые посты в модерацию не тащим
                    # (раньше до 20 постов с каждого нового канала разом летели
                    # в предложку и заваливали её)
                    await repo.set_channel_cursor(s, ch.name,
                                                  max(p["id"] for p in posts))
                    await s.commit()
                    log.info("Канал %s: первый проход — курсор %d, "
                             "без вставок", ch.name, max(p["id"] for p in posts))
                    continue
                new_posts = [p for p in posts if p["id"] > (ch.last_post_id or 0)]
                # F3: отредактированные старые посты (id ≤ курсора) — если автор
                # переписал пост-вакансию на «закрыто», закрываем её в БД.
                # t.me/s отдаёт текущее содержимое страницы, id не меняется.
                pre_cursor = ch.last_post_id or 0
                closed = 0
                for post in posts:
                    if post["id"] > pre_cursor or not post_is_closed(post.get("text", "")):
                        continue
                    if await repo.close_channel_vacancy(
                            s, f"tg:{ch.name}/{post['id']}"):
                        closed += 1
                if closed:
                    log.info("Канал %s: правки постов — закрыто %d вакансии(й)",
                             ch.name, closed)
                skipped = 0
                for post in new_posts:
                    # v1.7 T2: «ядовитый» пост (исключение в парсинге/БД)
                    # валит только себя: savepoint не портит сессию, курсор
                    # канала всё равно двигается, соседние посты и каналы
                    # обрабатываются как обычно
                    try:
                        async with s.begin_nested():
                            created = _parse_iso(post.get("created_at", ""))
                            if created and created < fresh_border:
                                skipped += 1  # старьё: окно свежести
                                reasons["old"] += 1
                                continue
                            if not looks_like_vacancy(post.get("text", "")):
                                skipped += 1
                                reasons["not_vacancy"] += 1
                                continue
                            if not is_allowed_language(post.get("text", ""),
                                                       self.cfg.vacancy_langs):
                                skipped += 1
                                reasons["lang"] += 1
                                continue
                            # v1.4: эвристический антискам — дропы/обнал,
                            # «предоплата», «лёгкие деньги» и т.п. в модерацию
                            # не тащим; курсор канала всё равно двигается
                            # (как у остальных пропущенных)
                            verdict = scam_check(post.get("text", ""))
                            if self.cfg.scam_filter_enabled and verdict.score >= SCAM_BLOCK_SCORE:
                                skipped += 1
                                reasons["scam"] += 1
                                log.info("Скам-фильтр: пост %s/%s пропущен (%s)",
                                         ch.name, post["id"],
                                         ", ".join(verdict.reasons))
                                continue
                            pv = parse_vacancy_text(
                                post["text"],
                                source=f"channel:{ch.name}",
                                external_id=f"tg:{ch.name}/{post['id']}",
                                posted_at_iso=post.get("created_at") or "",
                                extra_blocklist=channel_names,
                            )
                            # v1.5: оригинал поста — без url «оригинал» в карточке
                            # модерации не появлялся никогда, а кандидат не мог
                            # проверить источник вакансии
                            pv.url = f"https://t.me/{ch.name}/{post['id']}"
                            if not pv.has_direct_contact:
                                skipped += 1
                                reasons["no_contact"] += 1
                                continue  # прямой контакт рекрутера — обязательное требование
                            # v2.0 T6: автоодобрение канала ИЛИ
                            # автодоверие — доверен по истории решений
                            # человека И текст чист по скам-правилам
                            # (score == 0: строже флага/блока v1.7 T3)
                            use_auto = ch.auto_approve
                            if not use_auto and self.cfg.auto_trust_enabled:
                                if ch.name not in trust_cache:
                                    trust_cache[ch.name] = await repo.channel_trusted(
                                        s, ch.name, days=self.cfg.auto_trust_days,
                                        min_decided=self.cfg.auto_trust_min_decided,
                                        min_rate=self.cfg.auto_trust_min_rate)
                                    if trust_cache[ch.name] and ch.name not in trust_logged:
                                        trust_logged.add(ch.name)
                                        decided, rate = await repo.channel_trust_stats(
                                            s, ch.name, days=self.cfg.auto_trust_days)
                                        log.info("Канал @%s: автодоверие "
                                                 "(%d решений, rate %.2f)",
                                                 ch.name, decided, rate)
                                if trust_cache[ch.name] and verdict.score == 0:
                                    use_auto = True
                            # v1.7 T3: автоодобрение не выводит из-под
                            # антискама — пост с 2–3 баллами (флаг, но не
                            # блок) идёт в модерацию как обычный pending,
                            # а не сразу в общий пул: «возможный скам»
                            # должен видеть админ
                            auto_approve = use_auto and not (
                                self.cfg.scam_filter_enabled
                                and verdict.score >= SCAM_FLAG_SCORE)
                            if await repo.insert_parsed_vacancy(
                                    s, pv, ttl_days=self.cfg.vacancy_ttl_days,
                                    auto_approve=auto_approve):
                                inserted += 1
                            else:
                                skipped += 1
                                reasons["dup"] += 1  # дубликат (fingerprint/dedup_key)
                    except Exception:  # noqa: BLE001 — пост не тянет канал (v1.7 T2)
                        log.exception("Канал %s: пост %s не обработан — пропускаю",
                                      ch.name, post.get("id"))
                        self._pass_errors += 1
                        skipped += 1
                        reasons["error"] += 1
                        continue
                inserted_total += inserted
                skipped_total += skipped
                if new_posts:
                    await repo.set_channel_cursor(s, ch.name, max(p["id"] for p in new_posts))
                await s.commit()  # E1: каждый канал зафиксирован вместе с курсором
            except Exception as e:  # noqa: BLE001 — канал не тянет проход (v1.7 T2)
                # сбой обработки канала (БД и т.п.) — это не нездоровье
                # канала: channel_fail НЕ вызываем, курсор не двигаем
                # (посты попробуются снова), идём к следующему каналу
                await s.rollback()
                log.exception("Канал %s: обработка упала — канал пропущен", ch.name)
                self._pass_errors += 1
                await self._alert(f"воркер · канал {ch.name}",
                                  tail=traceback_tail(e))
                continue
            if inserted:
                log.info("Канал %s: +%d вакансий в модерацию", ch.name, inserted)
            if self.channel_pause:
                await asyncio.sleep(self.channel_pause)  # пауза между каналами
        # v1.8 T5: причины пропусков прохода — в пульс (run_once положит
        # их в worker_last_stats.reasons)
        self._pass_reasons = dict(reasons)
        return inserted_total, skipped_total

    # ------------------------------------------------------------ чаты

    # v2.6 T3: потолок роста окна скана (25→…→800); упершись — ре-анкор
    GROUP_WEB_MAX_WINDOW = 800
    # ре-анкор (полный поиск верха) не чаще раза в сутки на чат: полный
    # поиск — это ~50-200 запросов, гонять его каждый проход незачем
    GROUP_REANCHOR_SEC = 86400

    def _group_reader(self, name: str) -> GroupWebReader:
        """Читатель чата (кэш на процесс): общий с каналами транспорт,
        пульс /health на каждом запросе, пауза ≤ 0.6 с к t.me."""
        if name not in self._group_readers:
            self._group_readers[name] = GroupWebReader(
                self.channels, name,
                pause=max(0.0, min(self.channel_pause, 0.6)),
                window=self.cfg.group_web_window,
                on_request=_beat)
        return self._group_readers[name]

    async def _ingest_group_posts(
            self, s: AsyncSession, name: str, posts: list[dict],
            channel_names: frozenset[str],
            reasons: collections.Counter[str]) -> tuple[int, int]:
        """Посты чата через общий конвейер ingest_group_message (v2.6 T2:
        свежесть → вакансия → РУССКИЙ → удалёнка → антискам → контакт →
        дедуп/модерация). Возвращает (вставлено, пропущено)."""
        inserted = skipped = 0
        for p in posts:
            if self._stop.is_set():
                break
            reason = await ingest_group_message(
                s, self.cfg, name, p.get("id", 0), p.get("text", ""),
                _parse_iso(p.get("created_at", "")), channel_names)
            if reason == "inserted":
                inserted += 1
            else:
                skipped += 1
                reasons[reason] += 1
                if reason == "error":
                    self._pass_errors += 1
        return inserted, skipped

    async def groups_pass(self, s: AsyncSession) -> tuple[int, int]:
        """Чаты-источники (GROUP_SOURCES) — анонимно, без бота в чате.

        v2.6 T3: T2 упирался в то, что бота в чужой чат может добавить
        только его админ (CHAT_ADMIN_REQUIRED). Теперь чат читает сам
        воркер: embed-виджеты постов t.me/<name>/<id>?embed=1
        (app/tg_groups). Курсор — KV group_web_cursor:<name>:

        - первый проход: поиск верха (архипелаг-алгоритм) + догон
          свежего хвоста GROUP_WEB_BACKFILL id вниз от верха (0 — только
          курсор, семантика v1.2 каналов);
        - дальше: окно над курсором (новые сообщения всегда выше),
          окно растёт ×2 на пустых проходах и сбрасывается при находке;
          у потолка GROUP_WEB_MAX_WINDOW — ре-анкор поиском верха не
          чаще раза в сутки на чат;
        - правки «вакансия закрыта» ловим перепроверкой GROUP_WEB_RECHECK
          id под курсором (полный F3 с живыми правками даёт бот-участник
          T2, когда он есть — дубли невозможны: external_id один).

        Изоляция как у каналов: транзиент t.me — тихий час без штрафа,
        сбой чата — rollback + алерт F4, остальные чаты идут дальше.
        """
        if not self.cfg.group_sources:
            return 0, 0
        all_channels = await repo.list_channels(s)
        channel_names = frozenset(ch.name.lower() for ch in all_channels)
        reasons: collections.Counter[str] = collections.Counter()
        inserted_total = skipped_total = 0
        for name in self.cfg.group_sources:
            # v2.4 T2: пульс — в каждом чате (поиск верха до ~200 запросов)
            _beat()
            # v1.7 T6: остановка — текущий чат дообрабатывается, дальше нет
            if self._stop.is_set():
                break
            cur_key = f"group_web_cursor:{name}"
            ran_key = f"group_reanchor_at:{name}"
            cursor = int((await repo.kv_get(s, cur_key) or "0").strip() or 0)
            reader = self._group_reader(name)
            try:
                if not cursor:
                    # первый проход: якорь у верха + догон свежего хвоста
                    top = await reader.find_top()
                    if not top:
                        log.warning(
                            "Чат %s: верх не найден (пуст/недоступен) — "
                            "попробую в следующий проход", name)
                        await s.commit()
                        continue
                    backfill = self.cfg.group_web_backfill
                    if backfill > 0:
                        posts = []
                        for mid in range(max(1, top - backfill + 1),
                                         top + 1):
                            if self._stop.is_set():
                                break
                            m = await reader.fetch_message(mid)
                            if m:
                                posts.append(m)
                        ins, skip = await self._ingest_group_posts(
                            s, name, posts, channel_names, reasons)
                        inserted_total += ins
                        skipped_total += skip
                    await repo.kv_set(s, cur_key, str(top))
                    await s.commit()
                    log.info("Чат %s: первый проход — курсор %d "
                             "(догон хвоста: %d id)", name, top, backfill)
                    if self.channel_pause:
                        await asyncio.sleep(self.channel_pause)
                    continue
                window = self._group_windows.get(
                    name, self.cfg.group_web_window)
                posts, top = await reader.scan_above(cursor, window)
                # F3-лайт: перепроверка «вакансия закрыта» под курсором
                # (правки автора поста; посты без вакансий — no-op)
                if self.cfg.group_web_recheck and not self._stop.is_set():
                    closed = 0
                    for mid in range(max(1, cursor - self.cfg.group_web_recheck + 1),
                                     cursor + 1):
                        m = await reader.fetch_message(mid)
                        if m and post_is_closed(m.get("text", "")):
                            if await repo.close_channel_vacancy(
                                    s, f"tg:{name}/{mid}"):
                                closed += 1
                    if closed:
                        log.info("Чат %s: правки постов — закрыто %d "
                                 "вакансии(й)", name, closed)
                ins, skip = await self._ingest_group_posts(
                    s, name, posts, channel_names, reasons)
                inserted_total += ins
                skipped_total += skip
                if posts:
                    await repo.kv_set(s, cur_key, str(top))
                    self._group_windows[name] = self.cfg.group_web_window
                elif window >= self.GROUP_WEB_MAX_WINDOW:
                    # окно у потолка и пусто — ре-анкор не чаще раза/сутки
                    raw = await repo.kv_get(s, ran_key) or ""
                    last = _parse_iso(raw)
                    if last is None or (datetime.now(timezone.utc) - last) \
                            > timedelta(seconds=self.GROUP_REANCHOR_SEC):
                        await repo.kv_set(
                            s, ran_key,
                            datetime.now(timezone.utc).isoformat())
                        new_top = await reader.find_top()
                        if new_top > top:
                            log.warning(
                                "Чат %s: ре-анкор %d → %d (прыжок через "
                                "дыру id, хвост догоняем)", name, top, new_top)
                            backfill = self.cfg.group_web_backfill
                            if backfill > 0:
                                tail_posts = []
                                for mid in range(
                                        max(top + 1, new_top - backfill + 1),
                                        new_top + 1):
                                    if self._stop.is_set():
                                        break
                                    m = await reader.fetch_message(mid)
                                    if m:
                                        tail_posts.append(m)
                                ins, skip = await self._ingest_group_posts(
                                    s, name, tail_posts, channel_names,
                                    reasons)
                                inserted_total += ins
                                skipped_total += skip
                            await repo.kv_set(s, cur_key, str(new_top))
                            self._group_windows[name] = \
                                self.cfg.group_web_window
                else:
                    # пусто — окно растёт (тихий чат / волна удалений)
                    self._group_windows[name] = min(
                        window * 2, self.GROUP_WEB_MAX_WINDOW)
                await s.commit()
            except ChannelTransientError as e:
                # троттлинг t.me — не нездоровье чата: тихий час (v1.2)
                log.warning("Чат %s: t.me душит embed (%s) — тихий час",
                            name, e)
                await s.rollback()
                if self.channel_pause:
                    await asyncio.sleep(self.channel_pause * 3)
                continue
            except Exception as e:  # noqa: BLE001 — чат не тянет стадию
                log.exception("Чат %s: проход упал — чат пропущен", name)
                await s.rollback()
                self._pass_errors += 1
                await self._alert(f"воркер · чат {name}",
                                  tail=traceback_tail(e))
                continue
            if self.channel_pause:
                await asyncio.sleep(self.channel_pause)  # пауза между чатами
        # v1.8 T5: причины пропусков чатов мерджатся с канальными в пульс
        merged = collections.Counter(self._pass_reasons)
        merged.update(reasons)
        self._pass_reasons = dict(merged)
        return inserted_total, skipped_total

    async def hirify_pass(self, s: AsyncSession) -> tuple[int, int]:
        """Каталог hirify (официальный REST API) → только telegram-источники
        с бесплатными контактами.

        Каталог и детали публичны (анти-скрейпинг: сессия с TLS-отпечатком
        Chrome, ≤ HIRIFY_LIST_PAGES страниц, серверный фильтр
        contact_types=telegram); cookie нужна только контактам.

        Возвращает (вставлено, пропущено) — идёт в пульс воркера (C3).

        T2: дубликат (fingerprint/dedup_key уже в БД, своей строки нет) и
        карточка без бесплатных контактов получают надгробие — детали и
        контакты не дёргаются заново каждые 15 минут. Временные сбои
        (HirifyError, HirifySessionExpired, HirifyNoFreeContacts) надгробия
        не ставят: карточка будет попробована в следующем проходе.

        v1.7 T2: и ЛЮБОЕ другое исключение (ValueError из resp.json(), ошибка
        БД…) больше не валит весь проход — попытка карточки просто
        заканчивается, счётчик неудач растёт, после 3 проходов подряд
        «ядовитая» карточка получает надгробие; вставка — в savepoint,
        чтобы ошибка БД не ломала сессию остальным карточкам.

        v1.4: коммит ПОСЛЕ КАЖДОЙ карточки (как E1 в каналах). Раньше весь
        проход шёл одной транзакцией с коммитом в конце — обрыв посередине
        (httpx, БД, деплой) откатывал и вставленные вакансии, и надгробия
        SeenExternalId: следующий проход заново дёргал детали карточек и
        сжигал бюджет бесплатных контактов. Теперь обработанное зафиксировано
        — обрыв теряет максимум текущую карточку."""
        client = await self._ensure_hirify_logged_in()
        cards: dict[int, Card] = {}
        for feed in (self.cfg.hirify_feeds.split(",") or ["remote"]):
            _beat()  # v2.4 T2: пульс — в каждом фиде hirify
            feed = feed.strip()
            params = HIRIFY_FEED_PARAMS.get(feed, HIRIFY_FEED_PARAMS["remote"])
            try:
                for card in await client.fetch_catalog(params):
                    cards[card.vacancy_id] = card
            except Exception as e:  # noqa: BLE001
                log.warning("Hirify: фид %s не прочитан: %s", feed, e)
        log.info("Hirify: карточек в каталоге %d (все фиды)", len(cards))

        inserted = skipped = 0
        fresh_border = datetime.now(timezone.utc) - timedelta(days=self.cfg.channel_fresh_days)
        for card in cards.values():
            # v1.7 T6: остановка по SIGTERM/SIGINT — текущая карточка уже
            # обрабатывается, остальные пропускаем (обработанное закоммичено)
            if self._stop.is_set():
                break
            if not worth_taking(card, langs=self.cfg.vacancy_langs):
                skipped += 1
                continue
            # свежесть каталога: старые карточки на модерацию не тащим
            # (даты нет — не пропускаем: вдруг каталог молчит о времени)
            card_dt = _parse_iso(card.created_at or card.updated_at)
            if card_dt and card_dt < fresh_border:
                skipped += 1
                continue
            # дедуп: уже брали эту вакансию — детали не дёргаем повторно
            if await repo.vacancy_exists(s, f"hirify:{card.vacancy_id}"):
                continue
            # B6: до двух попыток на карточку — после протухшей сессии и
            # успешного перелогина повторяем ЭТУ ЖЕ карточку в том же проходе
            stop_pass = False
            for attempt in (0, 1):
                try:
                    detail = await client.fetch_detail(card.slug)
                    text = str(detail.get("clear_text") or detail.get("text") or "")
                    # v1.7 T3: антискам и «вакансия закрыта» — ДО запроса
                    # контактов, чтобы не жечь бесплатные попытки на карточку,
                    # которая не будет вставлена вовсе
                    verdict = scam_check(f"{card.title}\n{text}")
                    if ((self.cfg.scam_filter_enabled
                            and verdict.score >= SCAM_BLOCK_SCORE)
                            or post_is_closed(text)):
                        await repo.add_tombstone(
                            s, f"hirify:{card.vacancy_id}")
                        skipped += 1
                        break  # к следующей карточке (commit + пауза ниже)
                    res = await client.fetch_contacts(card.slug)
                    if not res.contacts:
                        # B6: карточка без бесплатных контактов — надгробие,
                        # чтобы не перезапрашивать её каждые 15 минут
                        async with s.begin_nested():
                            await repo.add_tombstone(
                                s, f"hirify:{card.vacancy_id}")
                        skipped += 1
                    else:
                        pv = card_to_parsed(card, text, res.contacts)
                        # v1.7 T3: флаг антискама (2–3 балла) гасит
                        # автоодобрение hirify — карточка уходит в модерацию
                        auto_approve = self.cfg.hirify_auto_approve and not (
                            self.cfg.scam_filter_enabled
                            and verdict.score >= SCAM_FLAG_SCORE)
                        # v1.7 T2: вставка в savepoint — ошибка БД (не
                        # IntegrityError) откатывает только вставку и не
                        # ломает сессию остальным карточкам
                        async with s.begin_nested():
                            inserted_ok = await repo.insert_parsed_vacancy(
                                s, pv, ttl_days=self.cfg.vacancy_ttl_days,
                                auto_approve=auto_approve)
                        if inserted_ok:
                            inserted += 1
                        else:
                            # T2: дубликат по fingerprint/dedup_key — строки
                            # в БД нет, и без надгробия каждый проход снова
                            # дёргает fetch_detail + fetch_contacts
                            async with s.begin_nested():
                                await repo.add_tombstone(
                                    s, f"hirify:{card.vacancy_id}")
                            skipped += 1
                    # успех (вставка/надгробие/нет контактов) — счётчик
                    # неудач этой карточки обнуляется (v1.7 T2)
                    self._card_fails.pop(card.vacancy_id, None)
                    break
                except HirifyNoFreeContacts:
                    log.warning("Hirify: бесплатные контакты исчерпаны — остаток пропускаю")
                    stop_pass = True
                    break
                except HirifySessionExpired:
                    log.warning("Hirify: сессия протухла — пробую перелогиниться")
                    if attempt == 0 and await self._relogin(client):
                        continue  # повтор этой же карточки с новой сессией
                    break  # перелогин не удался — до следующего прохода
                except HirifyError as e:
                    log.warning("Hirify: вакансия %s пропущена: %s", card.slug, e)
                    break
                except Exception as e:  # noqa: BLE001 — карточка не валит проход (v1.7 T2)
                    # неожидаемое (ValueError из resp.json(), ошибка БД):
                    # проход жив, карточка будет попробована в следующем
                    # проходе; после 3 неудач подряд — надгробие, чтобы не
                    # повторять «ядовитую» карточку вечно
                    fails = self._card_fails.get(card.vacancy_id, 0) + 1
                    self._card_fails[card.vacancy_id] = fails
                    self._pass_errors += 1
                    log.warning("Hirify: карточка %s упала (%s) — неудача %d",
                                card.slug, e, fails)
                    if fails >= 3:
                        await repo.add_tombstone(s, f"hirify:{card.vacancy_id}")
                        skipped += 1
                    break
            if stop_pass:
                break
            # v1.4: фиксируем каждую карточку отдельно — обрыв прохода
            # (сеть/БД/деплой) больше не откатывает обработанное
            await s.commit()
            await asyncio.sleep(3.0)  # «человеческий» темп
        if inserted:
            log.info("Hirify: +%d вакансий в модерацию (пропущено %d)",
                     inserted, skipped)
        return inserted, skipped

    async def cleanup_pass(self, s: AsyncSession) -> None:
        """Раз в сутки: вакансии старше TTL удаляются вместе с хвостами,
        kv чистится от протухших ключей (v1.3: счётчики прошлых дней,
        флаги по удалённым вакансиям/каналам)."""
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        if self._last_cleanup and (now - self._last_cleanup) < timedelta(hours=20):
            return
        removed = await repo.delete_expired_vacancies(
            s, self.cfg.vacancy_ttl_days, tombstone_days=self.cfg.tombstone_days)
        kv_removed = await repo.cleanup_kv(s)
        self._last_cleanup = now
        if removed or kv_removed:
            log.info("Уборка: удалено %d вакансий старше %d дней, %d kv-ключей",
                     removed, self.cfg.vacancy_ttl_days, kv_removed)

    # ------------------------------------------------------------ сессия hirify

    def _ensure_hirify(self) -> HirifyClient:
        if self._hirify is None:
            self._hirify = HirifyClient(
                cookie=self.cfg.hirify_cookie,
                list_pages=self.cfg.hirify_list_pages)
        return self._hirify

    async def _ensure_hirify_logged_in(self) -> HirifyClient:
        """Клиент hirify: без куки, но с кредами — логинимся сразу."""
        client = self._ensure_hirify()
        if not client.cookie and (self.cfg.hirify_email and self.cfg.hirify_password):
            try:
                await client.login(self.cfg.hirify_email, self.cfg.hirify_password)
                log.info("Hirify: стартовый логин прошёл (cookie %d симв.)",
                         len(client.cookie))
            except HirifyError as e:
                log.error("Hirify: стартовый логин не удался: %s", e)
        return client

    async def _relogin(self, client: HirifyClient) -> bool:
        if not (self.cfg.hirify_email and self.cfg.hirify_password):
            log.error("Hirify: сессия протухла, а кредов нет (HIRIFY_EMAIL/PASSWORD)")
            return False
        try:
            cookie = await client.login(self.cfg.hirify_email, self.cfg.hirify_password)
            log.info("Hirify: перелогин успешен (cookie %d симв.)", len(cookie))
            return True
        except HirifyError as e:
            log.error("Hirify: перелогин не удался: %s", e)
            return False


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
    worker = Worker(cfg)
    # v2.4 T2: GET /health на PORT (задаёт Railway) — ДО worker.start():
    # healthcheck видит живой процесс, пока идёт init_db/первый проход.
    # PORT не задан (локальный запуск, тесты) — сервер не поднимается.
    _beat()
    health_server = await _health.start_server((WORKER_LOOP,))
    # v1.7 T6: Railway шлёт SIGTERM при деплое — раньше процесс обрывался
    # посреди прохода. Теперь сигнал мягко будит паузу и завершает цикл;
    # текущая итерация канала/карточки доходит до конца (всё обработанное
    # уже закоммичено). NotImplementedError — Windows/эмуляторы без
    # add_signal_handler: там остаётся поведение по умолчанию (Ctrl+C).
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, worker.request_stop)
        except NotImplementedError:  # pragma: no cover — Windows
            pass
    try:
        await worker.start()
    finally:
        if health_server is not None:
            await health_server.cleanup()
        await worker.stop()


if __name__ == "__main__":
    asyncio.run(main())
