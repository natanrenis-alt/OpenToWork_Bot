"""v2.2 T6: верификация «математикой» только для рекрутерской части.

VERIFY_SCOPE=recruiter (дефолт): пример спрашивается только перед
рекрутерскими действиями — role:rec/role:both, команды /post /search
/favorites /myvacancies, reply-кнопки «📋 Разместить»/«🔎 Кандидаты»,
колбэки обработчиков recruiter.py, FSM-группы рекрутера. Кандидатский
онбординг неверифицированный проходит свободно; после верного ответа
сценарий продолжается (выбор роли — снова экран выбора). VERIFY_SCOPE=all
— прежнее поведение: пример у всех. Подписочный гейт остаётся для всех.
"""
from dataclasses import replace

from app import repo, texts
from app.handlers.candidate import CandW
from app.handlers.common import (
    RECRUITER_CB_PREFIXES, RECRUITER_COMMANDS, RECRUITER_REPLY_BUTTONS,
    Verify, is_recruiter_action,
)
from app.handlers.recruiter import RecW
from tests import tgmock
from tests.conftest import feed, get_state, set_state
from tests.tgmock import cbq, msg, upd

UID = 55  # неверифицированный (фикстура verified_user касается только 42)


def _texts(env) -> list[str]:
    return tgmock.sent_texts(env.main_bot)


def _asked(env) -> bool:
    return any(t.startswith(texts.VERIFY_ASK.split("{")[0]) for t in _texts(env))


def _asked_in(texts_list) -> bool:
    return any(t.startswith(texts.VERIFY_ASK.split("{")[0])
               for t in texts_list)


def _asked_since(env, n_calls: int) -> bool:
    """Был ли пример в сообщениях после n_calls-го вызова API."""
    from aiogram.methods import SendMessage
    tail = [c.text for c in env.main_bot.session.calls[n_calls:]
            if isinstance(c, SendMessage)]
    return _asked_in(tail)


class TestIsRecruiterAction:
    """Классификация событий: рекрутерское / прочее."""

    def test_recruiter_callbacks(self):
        for data in ("role:rec", "role:both", "post:start", "search:start",
                     "fav:0", "myvac:open", "cv:1:2", "ext:5", "sf:role:0"):
            cb = cbq(data, UID)
            assert is_recruiter_action(cb, None) is True, data

    def test_candidate_callbacks_not_recruiter(self):
        for data in ("role:cand", "vac:0", "fnd:0:1", "lkd:0", "cr:python:0",
                     "fq:daily", "settings:open", "profile:view", "pe:c:name",
                     "cand_extra:start", "gate:check", "verify:retry"):
            cb = cbq(data, UID)
            assert is_recruiter_action(cb, None) is False, data

    def test_recruiter_commands(self):
        assert set(RECRUITER_COMMANDS) == {"/post", "/search", "/favorites",
                                           "/myvacancies"}
        for cmd in RECRUITER_COMMANDS:
            assert is_recruiter_action(msg(cmd, UID), None) is True, cmd
        # @bot-хвост — тоже команда
        assert is_recruiter_action(msg("/post@hrvakslol_bot", UID), None) is True

    def test_other_commands_not_recruiter(self):
        for cmd in ("/start", "/menu", "/help", "/profile", "/vacancies",
                    "/find", "/liked", "/cancel", "/privacy"):
            assert is_recruiter_action(msg(cmd, UID), None) is False, cmd

    def test_reply_buttons(self):
        for text in RECRUITER_REPLY_BUTTONS:
            assert is_recruiter_action(msg(text, UID), None) is True, text
        assert is_recruiter_action(msg("🔎 Вакансии", UID), None) is False

    def test_recruiter_states(self):
        for state in (RecW.name.state, "VacW:title", "Search:query"):
            assert is_recruiter_action(msg("текст", UID), state) is True
        for state in (CandW.title.state, "Find:query", Verify.waiting_answer.state):
            assert is_recruiter_action(msg("текст", UID), state) is False

    def test_prefixes_cover_recruiter_file(self):
        """Префиксы действительно из обработчиков recruiter.py — каждый
        префикс уникален и не пересекается с кандидатскими кнопками."""
        assert "sf:" in RECRUITER_CB_PREFIXES
        # кандидатские префиксы не должны матчиться рекрутерскими
        for cand in ("vac:", "fnd:", "lkd:", "cr:", "lv:", "fq:", "pe:c:",
                     "cand_extra:", "ss:", "geo:"):
            assert not cand.startswith(RECRUITER_CB_PREFIXES), cand


class TestRecruiterScope:
    async def test_candidate_onboarding_without_question(self, env):
        """Кандидат без verified_at проходит весь быстрый старт без
        примера: роль → согласие → роли → уровни → периодичность."""
        await feed(env, upd(1, callback_query=cbq("role:cand", UID)))
        assert texts.CONSENT_ASK in _texts(env)
        assert not _asked(env)
        await feed(env, upd(2, callback_query=cbq("cand_consent:yes", UID)))
        assert await get_state(env, UID) == CandW.roles.state
        assert not _asked(env)

    async def test_post_gets_question(self, env):
        """Тот же пользователь по /post получает пример."""
        await feed(env, upd(1, callback_query=cbq("role:cand", UID)))
        await feed(env, upd(2, callback_query=cbq("cand_consent:yes", UID)))
        await feed(env, upd(3, message=msg("/post", UID)))
        assert _asked(env)
        assert await get_state(env, UID) == Verify.waiting_answer.state

    async def test_role_rec_gets_question_and_continues(self, env):
        """role:rec спрашивает пример; верный ответ возвращает к выбору
        роли, повторный клик открывает визард рекрутера."""
        await feed(env, upd(1, callback_query=cbq("role:rec", UID)))
        assert _asked(env)
        # верный ответ из FSM-данных
        fsm = await set_state(env, UID, None)
        data = await fsm.get_data()
        n = len(env.main_bot.session.calls)
        await feed(env, upd(2, message=msg(str(data["va"]), UID)))
        assert texts.VERIFY_OK in _texts(env)
        assert texts.ROLE_CHOICE in _texts(env)  # выбор роли снова
        assert await get_state(env, UID) is None
        # теперь рекрутерская роль открывается без вопроса
        n = len(env.main_bot.session.calls)
        await feed(env, upd(3, callback_query=cbq("role:rec", UID)))
        assert texts.REC_NAME in _texts(env)
        assert not _asked_since(env, n)

    async def test_reply_buttons_get_question(self, env):
        await feed(env, upd(1, message=msg("📋 Разместить", UID)))
        assert _asked(env)

    async def test_recruiter_callback_gets_question(self, env):
        await feed(env, upd(1, callback_query=cbq("fav:0", UID)))
        assert _asked(env)

    async def test_start_does_not_ask(self, env):
        """/start неверифицированного — меню без примера (дефолт scope)."""
        await feed(env, upd(1, message=msg("/start", UID)))
        assert not _asked(env)
        assert texts.ROLE_CHOICE in _texts(env)

    async def test_gate_still_required_for_all(self, env, sessions):
        """Подписочный гейт работает для всех — неверифицированный
        неподписанный не проходит и к кандидатскому флоу (настоящий Gate
        с «не участник» вместо мока)."""
        from aiogram.methods import GetChatMember
        from aiogram.types import ChatMemberLeft

        from app.gate import Gate
        from app.runner import _detach_routers, build_dispatcher

        async with sessions() as s:
            await repo.upsert_user(s, UID, "u55")
            await s.commit()
        gate = Gate("ch", "chat")
        env.main_bot.session.results[GetChatMember] = (
            lambda b, m: ChatMemberLeft(user=tgmock.tg_user(m.user_id)))
        _detach_routers()
        env.dp = build_dispatcher(env.ctx, gate)
        await feed(env, upd(1, callback_query=cbq("role:cand", UID)))
        assert texts.GATE_FAIL in _texts(env)
        assert texts.CONSENT_ASK not in _texts(env)


class TestAllScope:
    async def test_all_asks_everyone(self, env):
        """VERIFY_SCOPE=all — пример у всех (прежнее поведение)."""
        env.ctx.cfg = replace(env.ctx.cfg, verify_scope="all")
        await feed(env, upd(1, message=msg("/menu", UID)))
        assert _asked(env)

    async def test_all_start_asks(self, env):
        env.ctx.cfg = replace(env.ctx.cfg, verify_scope="all")
        await feed(env, upd(1, message=msg("/start", UID)))
        assert _asked(env)

    async def test_all_candidate_callback_blocked(self, env):
        env.ctx.cfg = replace(env.ctx.cfg, verify_scope="all")
        await feed(env, upd(1, callback_query=cbq("role:cand", UID)))
        assert _asked(env)
        assert texts.CONSENT_ASK not in _texts(env)


class TestConfigValidate:
    def test_default_is_recruiter(self, cfg):
        assert cfg.verify_scope == "recruiter"

    def test_rejects_bad_value(self):
        from app.config import Config
        cfg = Config(bot_token="1:t", admin_bot_token="2:t",
                     admin_ids=(1,), verify_scope="everyone")
        errs = cfg.validate()
        assert any("VERIFY_SCOPE" in e for e in errs)

    def test_accepts_both_values(self):
        from app.config import Config
        for ok in ("recruiter", "all"):
            cfg = Config(bot_token="1:t", admin_bot_token="2:t",
                         admin_ids=(1,), verify_scope=ok)
            assert not any("VERIFY_SCOPE" in e for e in cfg.validate())

    def test_env_override(self, monkeypatch):
        from app.config import load_config
        monkeypatch.setenv("VERIFY_SCOPE", "all")
        monkeypatch.setenv("BOT_TOKEN", "1:t")
        monkeypatch.setenv("ADMIN_BOT_TOKEN", "2:t")
        monkeypatch.setenv("ADMIN_IDS", "1")
        assert load_config().verify_scope == "all"
