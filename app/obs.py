"""F4: наблюдаемость — алерты об инцидентах админу, а не только в логи.

Необработанные исключения бота и падения стадий воркера раньше виднелись
только в журнале: админ узнавал о проблеме по жалобам пользователей или по
молчанию воркера (пульс C3 приходил через часы). Теперь каждый инцидент
уходит сообщением в админ-чат.

Чтобы инцидентный шторм не заспамил админ-чат (например, БД недоступна и
каждый апдейт падает), алерты троттлятся по категории: не чаще одного
сообщения в INCIDENT_MIN_INTERVAL_SEC, число «похожих» инцидентов за это
время прикладывается к следующему алерту. Троттлинг в памяти процесса:
после рестарта счётчики пустые, но и логи остаются — не страшно.
"""
from __future__ import annotations

import logging
import time
import traceback as _tb
from typing import Any

from aiogram import Bot

from . import texts

log = logging.getLogger("otw.obs")

# не чаще одного алерта в категорию за 10 минут
INCIDENT_MIN_INTERVAL_SEC = 600
# хвост трейсбека в сообщении (символы): админу хватит последнего кадра
INCIDENT_TAIL_LIMIT = 600

# category -> (monotonic последней отправки, сколько подавлено с тех пор)
_LAST: dict[str, tuple[float, int]] = {}

# отдельная ссылка на monotonic — тесты подменяют её, не трогая time-модуль
_now = time.monotonic


def reset_throttle() -> None:
    """Сброс троттлинга (тесты)."""
    _LAST.clear()


def traceback_tail(exc: BaseException,
                   limit: int = INCIDENT_TAIL_LIMIT) -> str:
    """Хвост трейсбека исключения (последние limit символов)."""
    text = "".join(_tb.format_exception(
        type(exc), exc, exc.__traceback__)).strip()
    return text[-limit:]


def _incident_text(category: str, detail: str, tail: str,
                   suppressed: int) -> str:
    """HTML-текст алерта. Пользовательские фрагменты экранируются:
    tail/detail могут содержать «<», ломающий parse_mode=HTML."""
    from aiogram import html

    text = texts.ALERT_INCIDENT.format(
        category=html.quote(category),
        detail=html.quote(detail),
        suppressed=texts.ALERT_INCIDENT_SUPPRESSED.format(n=suppressed)
        if suppressed else "",
        tail=f"\n\n<pre>{html.quote(tail)}</pre>" if tail else "")
    return text


async def alert_admin(bot: Bot, chat_id: int, category: str,
                      detail: str = "", tail: str = "") -> bool:
    """Алерт админу об инциденте (троттлируется по категории).

    True — сообщение ушло. Сбой отправки не пробрасывается наверх:
    алерт не должен ронять обработчик ошибок или стадию воркера.
    """
    now = _now()
    last, suppressed = _LAST.get(category, (None, 0))
    if last is not None and now - last < INCIDENT_MIN_INTERVAL_SEC:
        _LAST[category] = (last, suppressed + 1)
        log.debug("Инцидент [%s] подавлен троттлингом (всего +%d)",
                  category, suppressed + 1)
        return False
    try:
        await bot.send_message(chat_id, _incident_text(
            category, detail, tail, suppressed))
    except Exception as e:  # noqa: BLE001 — алерт не роняет вызывающего
        log.warning("Алерт инцидента [%s] не ушёл: %s", category, e)
        return False
    _LAST[category] = (now, 0)
    return True


def incident_state() -> dict[str, Any]:
    """Текущее состояние троттлинга (для тестов/диагностики)."""
    return dict(_LAST)
