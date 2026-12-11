"""Мок Telegram для хендлер-тестов: запись вызовов + заготовленные ответы.

Работает поверх Dispatcher.feed_update: строит Update/pydantic-объекты,
aiogram сам перепривязывает бота к вложенным объектам (шорткаты .answer()
работают). Bots создаются с MockSession — никаких реальных HTTP-вызовов.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, AsyncGenerator

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery, DeleteMessage, EditMessageReplyMarkup,
    EditMessageText, GetChatMember, GetFile, SendChatAction, SendMessage,
    SendDocument, SendPhoto, SetMyCommands, TelegramMethod,
)
from aiogram.types import (
    CallbackQuery, Chat, Document, File, Message, PhotoSize, TelegramObject,
    Update, User,
)
from aiogram.types import (
    ChatMemberLeft, ChatMemberMember,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MockSession(BaseSession):
    """make_request пишет метод в calls и возвращает результат из results.

    results: {ТипМетода: объект | callable(bot, method) -> объект}.
    Дефолты подобраны под потоки OpenToWork (карточки, файлы, эдиты).
    """

    def __init__(self, results: dict[type, Any] | None = None):
        super().__init__()
        self.calls: list[TelegramMethod] = []
        self.results: dict[type, Any] = results or {}

    def _default(self, bot: Bot, method: TelegramMethod) -> TelegramObject | bool:
        if isinstance(method, SendMessage):
            return Message(
                message_id=len(self.calls), date=_now(),
                chat=Chat(id=method.chat_id, type="private"))
        if isinstance(method, SendPhoto):
            return Message(
                message_id=len(self.calls), date=_now(),
                chat=Chat(id=method.chat_id, type="private"),
                photo=[PhotoSize(file_id="sent-photo", file_unique_id="u",
                                 width=1, height=1)])
        if isinstance(method, SendDocument):
            return Message(
                message_id=len(self.calls), date=_now(),
                chat=Chat(id=method.chat_id, type="private"),
                document=Document(file_id="sent-doc", file_unique_id="u"))
        if isinstance(method, GetFile):
            return File(file_id=method.file_id, file_unique_id="u",
                        file_size=64, file_path="docs/file.pdf")
        if isinstance(method, GetChatMember):
            return ChatMemberMember(
                user=User(id=method.user_id, is_bot=False, first_name="u"))
        if isinstance(method, (EditMessageText, EditMessageReplyMarkup,
                               AnswerCallbackQuery, DeleteMessage,
                               SendChatAction, SetMyCommands)):
            return True
        return True  # прочие методы — булево True

    async def make_request(self, bot: Bot, method: TelegramMethod,
                           timeout: int | None = None):
        self.calls.append(method)
        custom = self.results.get(type(method))
        if custom is None:
            return self._default(bot, method)
        if callable(custom):
            return custom(bot, method)
        return custom

    async def stream_content(self, url: str, headers: dict | None = None,
                             timeout: int = 30, chunk_size: int = 65536,
                             raise_for_status: bool = True,
                             ) -> AsyncGenerator[bytes, None]:
        yield b"fake-file-bytes"

    async def close(self) -> None:  # pragma: no cover — тестовый мок
        pass


def make_bot(token: str = "111111:main",
             results: dict[type, Any] | None = None) -> Bot:
    return Bot(token, session=MockSession(results),
               default=DefaultBotProperties(parse_mode="HTML"))


def download_stream(bot: Bot, payload: bytes) -> None:
    """v1.7 T7: подменить байты скачивания файла (download_file) — например,
    настоящий PDF, чтобы CV прошёл проверку сигнатуры."""
    async def _stream(url, headers=None, timeout=30, chunk_size=65536,
                      raise_for_status=True):
        yield payload

    bot.session.stream_content = _stream


# ---------------------------------------------------------------- builders


def tg_user(uid: int = 42, username: str = "u42",
            first_name: str = "Тест") -> User:
    return User(id=uid, is_bot=False, username=username, first_name=first_name)


def msg(text: str, uid: int = 42, mid: int = 1,
        username: str | None = "u42") -> Message:
    return Message(
        message_id=mid, date=_now(), text=text,
        chat=Chat(id=uid, type="private"),
        from_user=tg_user(uid, username=username))


def photo_msg(uid: int = 42, mid: int = 1) -> Message:
    return Message(
        message_id=mid, date=_now(),
        chat=Chat(id=uid, type="private"), from_user=tg_user(uid),
        photo=[PhotoSize(file_id="ph-file", file_unique_id="u",
                         width=10, height=10)])


def doc_msg(uid: int = 42, mid: int = 1, name: str = "cv.pdf",
            size: int = 1000) -> Message:
    """Документ-заготовка; size — file_size (v1.8 T9: проверки лимита CV)."""
    return Message(
        message_id=mid, date=_now(),
        chat=Chat(id=uid, type="private"), from_user=tg_user(uid),
        document=Document(file_id="doc-file", file_unique_id="u",
                          file_name=name, file_size=size))


def cbq(data: str, uid: int = 42, message: Message | None = None,
        username: str | None = "u42") -> CallbackQuery:
    return CallbackQuery(
        id=f"cb{uid}", from_user=tg_user(uid, username=username),
        chat_instance="ci", data=data,
        message=message if message is not None else msg(".", uid))


def upd(update_id: int, *, message: Message | None = None,
        callback_query: CallbackQuery | None = None,
        my_chat_member: Any = None) -> Update:
    return Update(update_id=update_id, message=message,
                  callback_query=callback_query, my_chat_member=my_chat_member)


def kicked_update(uid: int = 42) -> Update:
    u = tg_user(uid)
    chat = Chat(id=uid, type="private")
    from aiogram.types import ChatMemberUpdated
    return Update(update_id=9999, my_chat_member=ChatMemberUpdated(
        chat=chat, from_user=u, date=_now(),
        old_chat_member=ChatMemberMember(user=u),
        new_chat_member=ChatMemberLeft(user=u)))


def returned_update(uid: int = 42) -> Update:
    u = tg_user(uid)
    chat = Chat(id=uid, type="private")
    from aiogram.types import ChatMemberUpdated
    return Update(update_id=9999, my_chat_member=ChatMemberUpdated(
        chat=chat, from_user=u, date=_now(),
        old_chat_member=ChatMemberLeft(user=u),
        new_chat_member=ChatMemberMember(user=u)))


# ---------------------------------------------------------------- читатели


def sent_texts(bot: Bot) -> list[str]:
    return [c.text for c in bot.session.calls if isinstance(c, SendMessage)]


def sent_markups(bot: Bot) -> list[Any]:
    return [c.reply_markup for c in bot.session.calls
            if isinstance(c, SendMessage) and c.reply_markup]


def calls_of(bot: Bot, method_type: type) -> list[TelegramMethod]:
    return [c for c in bot.session.calls if isinstance(c, method_type)]
