"""Группы-источники: вакансии из ТГ-ЧАТОВ (супергрупп).

Каналы воркер читает анонимно через t.me/s, но у супергрупп (чатов)
веб-превью ПУСТОЕ — Telegram не показывает историю групп в t.me/s
(проверено живьём: даже у публичных супергрупп data-post нет).

Два пути чтения, общий конвейер:

- ОСНОВНОЙ (v2.6 T3): воркер сам читает чат анонимно embed-виджетами
  постов t.me/<name>/<id>?embed=1 (app/tg_groups + worker.groups_pass) —
  прав администратора и бота в чате НЕ нужно;
- опциональный ускоритель (v2.6 T2): бот-участник чата — сообщения
  прилетают апдейтами Bot API (этот модуль зовётся из мидлвари бота),
  правки «вакансия закрыта» закрываются мгновенно. Работает, только
  если админ чата добавил бота (у бота выключен privacy-режим:
  @BotFather → /setprivacy → Disable, ДО добавления).

Фильтры (требование владельца для чатов-источников): только вакансии на
РУССКОМ и только УДАЛЁНКА. Дальше — тот же конвейер, что у постов
каналов: окно свежести, детектор вакансии, антискам, парсинг, прямой
контакт, дедуп, модерация/автодоверие. external_id (tg:<чат>/<id>)
один у обоих путей — дублей не бывает.

Ингест живёт в боте (app/handlers/common.py) И в воркере
(worker.main.groups_pass) — функция одна, конвейер один.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app import repo
from app.config import Config
from app.parsing import is_allowed_language
from app.scam import SCAM_BLOCK_SCORE, SCAM_FLAG_SCORE, scam_check
from app.textparse import looks_like_vacancy, parse_vacancy_text, post_is_closed

log = logging.getLogger("otw.groups")

# Положительные признаки удалёнки (требуется хотя бы один: «только на
# удалёнке» = вакансия ОБЯЗАНА явно предлагать удалённую работу).
REMOTE_RE = re.compile(
    r"(?i)(?:удал[её]н|дистанцион|remote|\bwfh\b|work\s+from\s+home"
    r"|work\s+from\s+anywhere|из\s+любой\s+точки|\banywhere\b)")

# Гибрид — не удалёнка (офис упоминается и в удалённых вакансиях как
# справка «офис в Никосии не нужен», поэтому офис сам по себе не режем).
HYBRID_RE = re.compile(r"(?i)(гибрид|hybrid)")


def is_remote_only(text: str) -> bool:
    """Вакансия явно на удалёнке? Требуем положительный маркер удалёнки
    и отвергаем гибрид (гибрид = часть времени в офисе)."""
    t = text or ""
    if not REMOTE_RE.search(t):
        return False
    return not HYBRID_RE.search(t)


def post_url(chat_name: str, message_id: int) -> str:
    """Публичная ссылка на сообщение супергруппы."""
    return f"https://t.me/{chat_name}/{message_id}"


async def ingest_group_message(
    s: AsyncSession, cfg: Config, chat_name: str, message_id: int,
    text: str, created_at: datetime | None,
    channel_names: frozenset[str] = frozenset(),
) -> str:
    """Сообщение чата-источника → pending-вакансия. Возвращает причину:
    inserted | dup | old | not_vacancy | lang | not_remote | scam |
    no_contact — для лога и статистики. Исключений не бросает (сбой
    отдельного сообщения не должен тревожить поллинг).

    Фильтры: свежесть (окно каналов) → детектор вакансии → РУССКИЙ язык
    (строже воркера: для чатов требование владельца — только русский,
    без английского) → УДАЛЁНКА → антискам → парсинг → прямой контакт.
    """
    try:
        if created_at is not None:
            border = datetime.now(timezone.utc) - timedelta(days=cfg.channel_fresh_days)
            if created_at < border:
                return "old"  # нагон после простоя: старьё в модерацию не тащим
        if not looks_like_vacancy(text):
            return "not_vacancy"
        if not is_allowed_language(text, ("ru",)):
            return "lang"
        if not is_remote_only(text):
            return "not_remote"
        verdict = scam_check(text)
        if cfg.scam_filter_enabled and verdict.score >= SCAM_BLOCK_SCORE:
            log.info("Скам-фильтр: чат %s/%d пропущен (%s)",
                     chat_name, message_id, ", ".join(verdict.reasons))
            return "scam"
        pv = parse_vacancy_text(
            text,
            source=f"channel:{chat_name}",
            external_id=f"tg:{chat_name}/{message_id}",
            posted_at_iso=(created_at or datetime.now(timezone.utc)).isoformat(),
            extra_blocklist=channel_names,
        )
        pv.url = post_url(chat_name, message_id)
        if not pv.has_direct_contact:
            return "no_contact"
        # автодоверие по истории решений модератора — той же функцией, что
        # у каналов (работает по имени источника, строка Channel не нужна);
        # автоодобрение гасится флагом антискама (v1.7 T3-семантика)
        use_auto = False
        if cfg.auto_trust_enabled:
            trusted = await repo.channel_trusted(
                s, chat_name, days=cfg.auto_trust_days,
                min_decided=cfg.auto_trust_min_decided,
                min_rate=cfg.auto_trust_min_rate)
            use_auto = trusted and not (
                cfg.scam_filter_enabled and verdict.score >= SCAM_FLAG_SCORE)
        if await repo.insert_parsed_vacancy(
                s, pv, ttl_days=cfg.vacancy_ttl_days, auto_approve=use_auto):
            return "inserted"
        return "dup"  # дубликат (fingerprint/dedup_key)
    except Exception:  # noqa: BLE001 — сообщение не должно ронять поллинг
        log.exception("Чат %s: сообщение %d не обработано", chat_name, message_id)
        return "error"


async def handle_group_edit(
    s: AsyncSession, chat_name: str, message_id: int, text: str,
) -> bool:
    """Отредактированное сообщение чата: автор переписал пост на «вакансия
    закрыта» — закрываем одобренную вакансию (F3). True — закрыли."""
    if not post_is_closed(text or ""):
        return False
    closed = await repo.close_channel_vacancy(s, f"tg:{chat_name}/{message_id}")
    if closed:
        log.info("Чат %s: правка поста — вакансия %d закрыта", chat_name, message_id)
    return closed
