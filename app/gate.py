"""Гейт подписки: без канала и чата бот не работает.

Проверяем getChatMember для @Gambleworkvac и @gambleworkchat (бот должен
быть админом в обоих — иначе Telegram не отдаёт статус). Результат кэш-
ируется на GATE_CACHE_SEC секунд: кнопочные спам-нажатия не превращаются
в очередь API-запросов.
"""
from __future__ import annotations

import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError

log = logging.getLogger("otw.gate")

_OK_STATUSES = {"member", "administrator", "creator"}


class Gate:
    def __init__(self, channel: str, chat: str, cache_sec: int = 300) -> None:
        self.channel = channel.lstrip("@")
        self.chat = chat.lstrip("@")
        self.cache_sec = cache_sec
        self._cache: dict[int, tuple[float, bool]] = {}

    async def check(self, bot: Bot, user_id: int) -> bool:
        """Подписан ли пользователь на канал И чат. Ошибки API → последняя кэш-запись."""
        hit = self._cache.get(user_id)
        now = time.monotonic()
        if hit and now - hit[0] < self.cache_sec:
            return hit[1]
        ok = False
        try:
            for target in (f"@{self.channel}", f"@{self.chat}"):
                member = await bot.get_chat_member(target, user_id)
                if member.status not in _OK_STATUSES:
                    ok = False
                    break
                ok = True
        except TelegramAPIError as e:
            log.warning("Гейт: get_chat_member упал (%s) — используем прошлый результат", e)
            if hit:
                return hit[1]
            ok = False
        self._cache[user_id] = (now, ok)
        return ok

    def invalidate(self, user_id: int) -> None:
        self._cache.pop(user_id, None)
