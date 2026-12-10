"""v1.9 T7: старт предложки не спамит админ-чат.

Раньше каждый рестарт сервиса отправлял в админ-чат «✅ Предложка
запущена». Теперь — send_chat_action("typing"): доступность чата
проверяется теми же except-ветками (Forbidden / «chat not found»),
сообщения нет. Прогоняем runner.main() целиком на мок-ботах до чистой
остановки (wait_services стаб, поллинги — бесконечное ожидание).
"""
import asyncio
from types import SimpleNamespace

from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import GetMe, SendMessage, SendChatAction

from app import runner
from tests import tgmock


class _StubDP:
    """Диспетчер-заглушка: поллинг «крутится вечно», пока его не отменят."""

    async def start_polling(self, *args, **kwargs):
        await asyncio.Event().wait()


def _prepare(monkeypatch, cfg, main_bot, admin_bot):
    """Патчим окружение main(): конфиг, боты, диспетчеры, ожидание сервисов."""
    for bot in (main_bot, admin_bot):
        bot.session.results[GetMe] = SimpleNamespace(username="stub_bot")

    def _make_bot(token, default=None):
        return main_bot if token.startswith("111111") else admin_bot

    async def _ok_wait(tasks, stop_task):
        return False  # штатная остановка — main() проходит finally и выходит

    monkeypatch.setattr("app.runner.load_config", lambda: cfg)
    monkeypatch.setattr("app.runner.Bot", _make_bot)
    monkeypatch.setattr("app.runner.build_dispatcher",
                        lambda ctx, gate: _StubDP())
    monkeypatch.setattr("app.runner.build_admin_dispatcher",
                        lambda ctx: _StubDP())
    monkeypatch.setattr("app.runner.wait_services", _ok_wait)


class TestStartupNoSpam:
    async def test_chat_action_instead_of_message(self, monkeypatch, cfg):
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")
        _prepare(monkeypatch, cfg, main_bot, admin_bot)

        await runner.main()

        actions = tgmock.calls_of(admin_bot, SendChatAction)
        assert actions, "send_chat_action при старте не вызван"
        assert actions[0].chat_id == cfg.admin_chat_id
        assert actions[0].action == "typing"
        # сообщения «Предложка запущена» больше нет — как и любого SendMessage
        # в админ-чат на старте
        assert not any("Предложка запущена" in (c.text or "")
                       for c in tgmock.calls_of(admin_bot, SendMessage))

    async def test_forbidden_same_error_log(self, monkeypatch, cfg, caplog):
        """Админ не нажал /start: тот же error-лог, что и раньше."""
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")

        def _forbidden(bot, method):
            raise TelegramForbiddenError(
                method=method, message="bot was blocked by the user")

        admin_bot.session.results[SendChatAction] = _forbidden
        _prepare(monkeypatch, cfg, main_bot, admin_bot)

        with caplog.at_level("ERROR"):
            await runner.main()

        assert any(r.levelname == "ERROR"
                   and "недоступен для предложки" in r.message
                   for r in caplog.records)
        # сервис при этом стартует и чисто останавливается
        assert not any("Предложка запущена" in (c.text or "")
                       for c in tgmock.calls_of(admin_bot, SendMessage))
