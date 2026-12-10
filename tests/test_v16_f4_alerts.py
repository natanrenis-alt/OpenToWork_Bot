"""F4: алерты об инцидентах — админ узнаёт не из логов.

Необработанные исключения бота (errors_handler) и падения стадий воркера
(run_once) уходят троттлированным алертом в админ-чат: не чаще раза в
INCIDENT_MIN_INTERVAL_SEC на категорию, с хвостом трейсбека (экранированным
— «<» в тексте ошибки ломал parse_mode=HTML), с числом подавленных похожих.
"""
import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.methods import SendMessage
from aiogram.types import ErrorEvent, Update

from app import obs
from app.runner import errors_handler
from tests import tgmock
from tests.tgmock import msg, upd
from worker.main import Worker


@pytest.fixture(autouse=True)
def _obs_reset():
    obs.reset_throttle()
    yield
    obs.reset_throttle()


def _bot() -> Bot:
    return tgmock.make_bot("444444:obs")


class TestAlertAdmin:
    async def test_first_alert_sends(self):
        bot = _bot()
        ok = await obs.alert_admin(bot, 100, "бот", detail="message от 42",
                                   tail="RuntimeError: boom")
        assert ok is True
        texts_ = [c.text for c in tgmock.calls_of(bot, SendMessage)]
        assert len(texts_) == 1
        assert "Инцидент" in texts_[0]
        assert "бот" in texts_[0]
        assert "RuntimeError: boom" in texts_[0]
        assert "message от 42" in texts_[0]

    async def test_throttled_per_category(self):
        bot = _bot()
        assert await obs.alert_admin(bot, 100, "бот") is True
        for _ in range(3):
            assert await obs.alert_admin(bot, 100, "бот") is False
        assert len(tgmock.calls_of(bot, SendMessage)) == 1
        # другая категория не троттлится
        assert await obs.alert_admin(
            bot, 100, "воркер · channels_pass") is True
        assert len(tgmock.calls_of(bot, SendMessage)) == 2

    async def test_suppressed_count_in_next_alert(self, monkeypatch):
        clock = {"t": 100.0}
        monkeypatch.setattr(obs, "_now", lambda: clock["t"])
        bot = _bot()
        assert await obs.alert_admin(bot, 100, "бот") is True
        assert await obs.alert_admin(bot, 100, "бот") is False
        assert await obs.alert_admin(bot, 100, "бот") is False
        clock["t"] += obs.INCIDENT_MIN_INTERVAL_SEC + 1
        assert await obs.alert_admin(bot, 100, "бот") is True
        texts_ = [c.text for c in tgmock.calls_of(bot, SendMessage)]
        assert "(+2 похожих" in texts_[-1]

    async def test_tail_escaped(self):
        """«<» в тексте ошибки/трейсбека не ломает разметку алерта."""
        bot = _bot()
        await obs.alert_admin(bot, 100, "бот", tail="<Frame> <bad> & stuff")
        text = tgmock.calls_of(bot, SendMessage)[0].text
        assert "&lt;Frame&gt;" in text
        assert "<Frame>" not in text.replace("<pre>", "")

    async def test_send_failure_does_not_raise(self):
        bot = _bot()

        def boom(bot_, method):
            raise RuntimeError("chat not found")

        bot.session.results[SendMessage] = boom
        assert await obs.alert_admin(bot, 100, "бот") is False
        # после неудачи троттлинг не ставится: следующий алерт пробует снова
        bot.session.results.pop(SendMessage, None)
        assert await obs.alert_admin(bot, 100, "бот") is True

    def test_traceback_tail(self):
        try:
            raise ValueError("specific-marker")
        except ValueError as e:
            tail = obs.traceback_tail(e)
        assert "specific-marker" in tail
        assert len(tail) <= obs.INCIDENT_TAIL_LIMIT


class TestRunnerErrorsHandler:
    async def test_exception_alerts_admin(self, env):
        event = ErrorEvent(update=upd(1, message=msg("/menu", 42)),
                           exception=RuntimeError("boom-marker"))
        assert await errors_handler(event, env.ctx) is True
        alerts = [c.text for c in tgmock.calls_of(env.admin_bot, SendMessage)]
        assert any("Инцидент" in t and "boom-marker" in t for t in alerts)

    async def test_alert_failure_does_not_break_handler(self, env):
        """Сбой отправки алерта не роняет error-хвост: юзеру всё ещё
        уходит ERROR_HINT."""
        raw = upd(1, message=msg("/menu", 42))
        # монтируем мок-бота: без feed_update шорткат .answer() без бота
        update = Update.model_validate(raw.model_dump(),
                                       context={"bot": env.main_bot})
        event = ErrorEvent(update=update, exception=RuntimeError("boom"))
        env.ctx.admin_bot.session.results[SendMessage] = (
            lambda bot_, method: (_ for _ in ()).throw(
                TelegramAPIError(method=method, message="chat not found")))
        assert await errors_handler(event, env.ctx) is True
        assert any("Что-то пошло не так" in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_not_modified_no_alert(self, env):
        """«message is not modified» — штатный эдит: без лога и без алерта."""
        event = ErrorEvent(
            update=Update(update_id=1),
            exception=TelegramBadRequest(
                method=SendMessage(chat_id=1, text="x"),
                message="Bad Request: message is not modified"))
        before = len(tgmock.calls_of(env.admin_bot, SendMessage))
        assert await errors_handler(event, env.ctx) is True
        assert len(tgmock.calls_of(env.admin_bot, SendMessage)) == before


class TestWorkerStageAlert:
    async def test_stage_failure_alerts(self, cfg, sessions, monkeypatch):
        """Падение стадии воркера (сбой на входе channels_pass) → алерт."""
        import worker.main as wmain

        w = Worker(cfg, channel_pause=0)
        w._alert_bot = tgmock.make_bot("555555:worker-alert")

        async def boom(s):
            raise RuntimeError("db exploded")

        monkeypatch.setattr(wmain.repo, "list_channels", boom)
        stats = await w.run_once()
        assert stats["channels"] == 0  # стадия упала, остальные живы
        alerts = [c.text for c in tgmock.calls_of(w._alert_bot, SendMessage)]
        assert any("Инцидент" in t
                   and "воркер · channels_pass" in t
                   and "db exploded" in t for t in alerts)

    async def test_alert_bot_created_lazily(self, cfg):
        """Без инцидента Bot для алертов не создаётся вовсе."""
        from tests.test_spec_e import make_worker as mk

        w = mk(cfg, {})
        assert w._alert_bot is None
