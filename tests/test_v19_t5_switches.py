"""v1.9 T5: аварийные рубильники GATE_ENABLED и VERIFY_ENABLED.

GATE_ENABLED=false — Gate всегда пропускает, без обращений к Telegram
(check/self_check); VERIFY_ENABLED=false — неверифицированный пользователь
не получает пример «человек ли ты». Дефолты — прежнее поведение.
"""
from dataclasses import replace

import pytest
from aiogram.methods import GetChatMember
from aiogram.types import ChatMemberLeft

from app import repo, texts
from app.gate import Gate
from app.runner import _detach_routers, build_dispatcher
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import msg, upd


@pytest.fixture
async def nogate_env(env):
    """Диспетчер с настоящим выключенным Gate (GATE_ENABLED=false)."""
    gate = Gate("ch", "chat", enabled=False)
    _detach_routers()
    env.dp = build_dispatcher(env.ctx, gate)
    return env


def _texts(env) -> list[str]:
    return tgmock.sent_texts(env.main_bot)


class TestConfig:
    def test_defaults_true(self, cfg):
        assert cfg.gate_enabled is True
        assert cfg.verify_enabled is True

    def test_env_overrides(self, monkeypatch):
        from app.config import load_config

        monkeypatch.setenv("BOT_TOKEN", "1:t")
        monkeypatch.setenv("ADMIN_BOT_TOKEN", "2:t")
        monkeypatch.setenv("ADMIN_IDS", "1")
        monkeypatch.setenv("GATE_ENABLED", "false")
        monkeypatch.setenv("VERIFY_ENABLED", "0")
        cfg = load_config()
        assert cfg.gate_enabled is False
        assert cfg.verify_enabled is False


class TestGateDisabled:
    async def test_check_true_without_api(self):
        """check() сразу True — ни одного обращения к Telegram."""
        gate = Gate("ch", "chat", enabled=False)
        bot = tgmock.make_bot()
        assert await gate.check(bot, 42) is True
        assert tgmock.calls_of(bot, GetChatMember) == []

    async def test_self_check_nothing(self):
        gate = Gate("ch", "chat", enabled=False)
        bot = tgmock.make_bot()
        await gate.self_check(bot)
        assert tgmock.calls_of(bot, GetChatMember) == []

    async def test_start_skips_gate_for_unsubscribed(self, nogate_env):
        """/start неподписанного — сразу меню, без запроса подписки.

        GetChatMember на любой исход отвечает «не участник»: если бы
        гейт дёрнул API, пользователь увидел бы WELCOME с кнопками."""
        bot = nogate_env.main_bot
        bot.session.results[GetChatMember] = (
            lambda b, m: ChatMemberLeft(user=tgmock.tg_user(m.user_id)))
        await feed(nogate_env, upd(1, message=msg("/start", 42, 1)))
        assert tgmock.calls_of(bot, GetChatMember) == []
        assert texts.WELCOME not in _texts(nogate_env)
        assert texts.ROLE_CHOICE in _texts(nogate_env)

    async def test_non_start_event_passes_middleware(self, nogate_env, sessions):
        """И middleware не гейтит: команда /menu без подписки — меню."""
        await feed(nogate_env, upd(1, message=msg("/menu", 42, 1)))
        assert texts.GATE_FAIL not in _texts(nogate_env)
        assert texts.ROLE_CHOICE in _texts(nogate_env)


class TestVerifyDisabled:
    async def test_start_no_example(self, env, sessions):
        """/start неверифицированного — сразу меню, примера нет."""
        env.ctx.cfg = replace(env.ctx.cfg, verify_enabled=False)
        # uid 55 не верифицирован (фикстура verified_user касается только 42)
        await feed(env, upd(1, message=msg("/start", 55, 1)))
        assert texts.VERIFY_ASK not in _texts(env)
        assert texts.ROLE_CHOICE in _texts(env)

    async def test_middleware_no_example(self, env, sessions):
        """Middleware тоже не спрашивает пример: /menu неверифицированного
        проходит к меню."""
        env.ctx.cfg = replace(env.ctx.cfg, verify_enabled=False)
        await feed(env, upd(1, message=msg("/menu", 55, 1)))
        assert texts.VERIFY_ASK not in _texts(env)
        assert texts.ROLE_CHOICE in _texts(env)

    async def test_gate_check_callback_no_example(self, env, sessions):
        """Кнопка «Проверить подписку» неверифицированного — меню без
        примера."""
        env.ctx.cfg = replace(env.ctx.cfg, verify_enabled=False)
        await feed(env, upd(1, message=msg("/start", 55, 1)))
        await feed(env, upd(2, callback_query=tgmock.cbq("gate:check", 55)))
        assert texts.VERIFY_ASK not in _texts(env)
        assert texts.GATE_OK in _texts(env)

    async def test_defaults_still_ask_example(self, env, sessions):
        """v2.2 T6: дефолт (VERIFY_SCOPE=recruiter) — пример только на
        рекрутерском действии; /start неверифицированного — сразу меню."""
        await feed(env, upd(1, message=msg("/start", 55, 1)))
        assert not any(t.startswith(texts.VERIFY_ASK.split("{")[0])
                       for t in _texts(env))
        assert texts.ROLE_CHOICE in _texts(env)
        await feed(env, upd(2, message=msg("/post", 55, 2)))
        assert any(t.startswith(texts.VERIFY_ASK.split("{")[0])
                   for t in _texts(env))
        async with sessions() as s:
            u = await repo.get_user(s, 55)
            assert u is not None and u.verified_at is None


class TestRunnerWiring:
    def test_gate_created_with_cfg_flag(self):
        """runner.main строит Gate с enabled=cfg.gate_enabled — проверяем
        по исходнику, чтобы не поднимать весь сервис."""
        import inspect

        from app import runner

        src = inspect.getsource(runner.main)
        assert "enabled=cfg.gate_enabled" in src
