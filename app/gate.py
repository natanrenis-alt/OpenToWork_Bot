"""Гейт подписки: без канала и чата бот не работает.

Проверяем getChatMember для @Gambleworkvac и @gambleworkchat (бот должен
быть админом в обоих — иначе Telegram не отдаёт статус). Положительный
результат кэшируется на GATE_CACHE_SEC (300 с), отрицательный — на
GATE_NEG_CACHE_SEC (10 с): только что подписавшийся не ждёт 5 минут.
Ошибка Telegram API в кэш не пишется вовсе.

v1.4: при ошибке API метод возвращает None («неизвестно»), а не False:
раньше сбой Telegram на незакэшированном пользователе говорил
подписанному человеку «вы не подписаны». None = «проверка сейчас
недоступна» — вызывающие показывают своё сообщение вместо приговора.
"""
from __future__ import annotations

import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

log = logging.getLogger("otw.gate")

_OK_STATUSES = {"member", "administrator", "creator"}
_ADMIN_STATUSES = {"administrator", "creator"}
_CACHE_MAX_ENTRIES = 5000  # D4: потолок кэша гейта


def _is_member(member) -> bool:
    """Участник: обычные статусы или restricted с is_member=True.

    restricted с is_member — участник «только чтение» (замьючен, но в чате):
    подписка есть, доступ открываем.
    """
    if member.status in _OK_STATUSES:
        return True
    return member.status == "restricted" and bool(getattr(member, "is_member", False))


class Gate:
    def __init__(self, channel: str, chat: str, cache_sec: int = 300,
                 neg_cache_sec: int = 10, enabled: bool = True) -> None:
        self.channel = channel.lstrip("@")
        self.chat = chat.lstrip("@")
        self.cache_sec = cache_sec
        self.neg_cache_sec = neg_cache_sec
        # v1.9 T5: выключенный гейт (GATE_ENABLED=false) всегда пропускает —
        # аварийный рубильник без обращений к Telegram
        self.enabled = enabled
        self._cache: dict[int, tuple[float, bool]] = {}

    async def check(self, bot: Bot, user_id: int) -> bool | None:
        """Подписан ли пользователь на канал И чат.

        Положительный ответ живёт cache_sec, отрицательный — neg_cache_sec.
        При ошибке API результат в кэш не пишется: возвращаем последнюю
        известную запись (даже просроченную), а если данных нет вообще —
        None «неизвестно» (v1.4): это НЕ «не подписан», проверка просто
        недоступна.

        D4: кэш ограничен — при >5000 записей перед поиском выбрасываем
        просроченные (раньше словарь рос без ограничений).
        """
        if not self.enabled:
            return True
        now = time.monotonic()
        if len(self._cache) > _CACHE_MAX_ENTRIES:
            self._cleanup(now)
        hit = self._cache.get(user_id)
        if hit and now - hit[0] < (self.cache_sec if hit[1] else self.neg_cache_sec):
            return hit[1]
        try:
            for target in (f"@{self.channel}", f"@{self.chat}"):
                member = await bot.get_chat_member(target, user_id)
                if not _is_member(member):
                    ok = False
                    break
                ok = True
        except TelegramAPIError as e:
            log.warning("Гейт: get_chat_member упал (%s) — используем прошлый "
                        "результат, при отсутствии — «неизвестно»", e)
            return hit[1] if hit is not None else None
        self._cache[user_id] = (now, ok)
        return ok

    def _cleanup(self, now: float) -> None:
        """D4: выбрасываем записи старше cache_sec — кэш не растёт вечно."""
        stale = [uid for uid, (ts, _ok) in self._cache.items()
                 if now - ts >= self.cache_sec]
        for uid in stale:
            del self._cache[uid]
        if stale:
            log.debug("Гейт: чистка кэша — удалено %d просроченных записей",
                      len(stale))

    def invalidate(self, user_id: int) -> None:
        self._cache.pop(user_id, None)

    async def self_check(self, bot: Bot) -> None:
        """Бот должен быть админом в обоих чатах — иначе getChatMember не
        отдаёт статусы участников и гейт всегда отвечает «не подписан»."""
        if not self.enabled:
            return
        for target in (f"@{self.channel}", f"@{self.chat}"):
            try:
                member = await bot.get_chat_member(target, bot.id)
                ok = member.status in _ADMIN_STATUSES
            except TelegramAPIError as e:
                log.warning("Гейт: self_check для @%s упал: %s", target, e)
                ok = False
            if not ok:
                log.error("Бот должен быть админом в @%s — иначе гейт подписки "
                          "не работает", target.lstrip("@"))
