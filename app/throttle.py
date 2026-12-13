"""Защита от флуда: скользящее окно апдейтов на пользователя (T3).

Каждое нажатие кнопки открывает сессию БД и может вызвать getChatMember —
без рейт-лимита флуд-атака лупит и базу, и Telegram API. Outer-мидлварь
пропускает не более THROTTLE_EVENTS апдейтов за THROTTLE_WINDOW_SEC секунд
на пользователя; 0 в любой из переменных отключает проверку.

Лимитируются обычные пользователи: админы (god mode) и события без автора
(channel_post, my_chat_member, …) проходят как есть. CallbackQuery при
превышении получает тост «⏳ Не так быстро»; Message молча отбрасывается,
но раз за окно пользователю всё же отвечаем текстом — чтобы он понял,
почему бот «не отвечает».

Хранилище — память процесса: после рестарта счётчики обнуляются. Задача —
сбить шквал, а не наказать нарушителя, поэтому окно короткое.
"""
from __future__ import annotations

import collections
import time

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

TEXT = "⏳ Не так быстро"
# раз в столько вызовов вычищаем записи без событий внутри окна
_CLEANUP_EVERY = 1000


class ThrottleMiddleware(BaseMiddleware):
    """Скользящее окно на пользователя: до access_middleware (T3).

    Регистрируется outer-мидлварью РАНЬШЕ access_middleware: отброшенный
    апдейт не открывает сессию БД и не дёргает Telegram — в этом и смысл.
    Порядок регистрации outer-мидлварей = порядок выполнения.
    """

    def __init__(self, cfg) -> None:
        self.events = int(cfg.throttle_events)
        self.window = float(cfg.throttle_window_sec)
        self.cfg = cfg
        # user_id -> моменты (monotonic) событий внутри окна
        self._hits: dict[int, collections.deque[float]] = {}
        # user_id -> момент последнего текстового ответа «Не так быстро»
        self._last_text: dict[int, float] = {}
        self._calls = 0

    async def __call__(self, handler, event: TelegramObject, data):
        if self.events <= 0 or self.window <= 0:
            return await handler(event, data)  # выключено конфигом
        user = data.get("event_from_user")
        if user is None or self.cfg.is_admin(user.id):
            return await handler(event, data)

        now = time.monotonic()
        self._calls += 1
        if self._calls % _CLEANUP_EVERY == 0:
            self._cleanup(now)

        dq = self._hits.setdefault(user.id, collections.deque())
        while dq and now - dq[0] >= self.window:
            dq.popleft()
        if len(dq) >= self.events:
            await self._deny(event, user.id, now)
            return  # апдейт отброшен — хендлер не вызывается
        dq.append(now)
        return await handler(event, data)

    async def _deny(self, event: TelegramObject, user_id: int,
                    now: float) -> None:
        if isinstance(event, CallbackQuery):
            try:
                await event.answer(TEXT, show_alert=False)
            except Exception:  # noqa: BLE001 — старый payload и пр., не шумим
                pass
            return
        if isinstance(event, Message):
            # группы-источники: молча — бот в чужом чате не должен
            # отвечать «Не так быстро» участникам (спам в чате)
            if (getattr(event.chat, "type", "") or "") != "private":
                return
            last = self._last_text.get(user_id)
            if last is None or now - last >= self.window:
                self._last_text[user_id] = now
                try:
                    await event.answer(TEXT)
                except Exception:  # noqa: BLE001 — чат мог исчезнуть
                    pass
            # остальные сообщения окна — молча

    def _cleanup(self, now: float) -> None:
        """Выкидываем пользователей без событий внутри окна (T3 п.1)."""
        for uid in [u for u, dq in self._hits.items()
                    if not dq or now - dq[-1] >= self.window]:
            del self._hits[uid]
        for uid in [u for u, t in self._last_text.items()
                    if now - t >= self.window]:
            del self._last_text[uid]
