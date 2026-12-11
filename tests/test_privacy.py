"""T5: согласие кандидата на обработку данных (PII) + команда /privacy.

Визард кандидата начинается с экрана согласия; «Отмена» очищает FSM,
«Согласен» ведёт на шаг имени, момент согласия попадает в БД
(candidate_profiles.consent_at). /privacy отвечает текстом о данных из
любого состояния.
"""
from __future__ import annotations

from app import repo, texts
from app.handlers.candidate import CandW
from tests import tgmock
from tests.conftest import feed, get_state
from tests.test_block_a import markup_datas, run_candidate_wizard
from tests.tgmock import cbq, msg, upd


def sent(env) -> list[str]:
    return tgmock.sent_texts(env.main_bot)


class TestConsentScreen:
    async def test_wizard_starts_at_consent(self, env):
        """Вход в визард (role:cand) — экран согласия, анкета не началась."""
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        assert await get_state(env, 42) == CandW.consent.state
        assert texts.CONSENT_ASK in sent(env)
        # кнопки согласия пришли
        assert "cand_consent:yes" in markup_datas(env.main_bot)
        assert "cand_consent:no" in markup_datas(env.main_bot)
        # имя не спрашивали — до согласия
        assert texts.CAND_NAME not in sent(env)

    async def test_both_profile_also_asks_consent(self, env):
        """Ветка «оба профиля» тоже начинается с согласия."""
        await feed(env, upd(1, callback_query=cbq("role:both", 42)))
        assert await get_state(env, 42) == CandW.consent.state
        assert texts.CONSENT_ASK in sent(env)

    async def test_decline_clears_state(self, env):
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(2, callback_query=cbq("cand_consent:no", 42)))
        assert await get_state(env, 42) is None
        assert texts.CONSENT_DECLINED in sent(env)
        async with env.sessions() as s:
            assert await repo.get_candidate(s, 42) is None

    async def test_accept_leads_to_name_step(self, env):
        """v2.2 T5: после согласия — быстрый старт, сразу выбор ролей;
        шаг имени пропускается (имя берётся из Telegram)."""
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(2, callback_query=cbq("cand_consent:yes", 42)))
        assert await get_state(env, 42) == CandW.roles.state
        assert texts.CAND_ROLES in sent(env)


class TestConsentSaved:
    async def test_consent_at_saved_after_full_wizard(self, env, sessions):
        """После полного прохождения визарда consent_at не NULL."""
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:daily", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            assert cand.consent_at is not None

    async def test_no_consent_no_profile(self, env, sessions):
        """Отказ на экране согласия — профиля нет ни после отказа, ни после
        попытки продолжить ввод текстом."""
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(2, callback_query=cbq("cand_consent:no", 42)))
        # текст после отказа не продлевает несозданную анкету
        await feed(env, upd(3, message=msg("Анна Ковалёва", 42)))
        async with env.sessions() as s:
            assert await repo.get_candidate(s, 42) is None


class TestPrivacyCommand:
    async def test_privacy_answers(self, env):
        await feed(env, upd(1, message=msg("/privacy", 42)))
        assert texts.PRIVACY_TEXT in sent(env)

    async def test_privacy_inside_wizard(self, env):
        """/privacy не сбивает визард: отвечает текстом и остаёмся на шаге."""
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(2, message=msg("/privacy", 42)))
        assert texts.PRIVACY_TEXT in sent(env)
        assert await get_state(env, 42) == CandW.consent.state
