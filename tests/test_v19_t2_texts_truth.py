"""v1.9 T2: единые источники правды для лимитов и форматов в текстах.

Подсказки не должны врать: «Минимум 100 символов» при реальном
CAND_ABOUT_MIN=60 (ошибка показывает настоящее число), «PDF, DOCX» при
семи допустимых расширениях CV_EXTENSIONS, литерал 100 в vac_desc при
константе QUICK_TEXT_MIN.
"""
from app import texts
from app.handlers.candidate import CV_EXTENSIONS
from app.handlers.recruiter import QUICK_TEXT_MIN, VacW
from tests.conftest import feed, get_state, set_state
from tests.tgmock import msg, upd


class TestAboutTexts:
    def test_cand_about_has_no_stale_100(self):
        """CAND_ABOUT не обещает минимум 100 — его показывает ошибка."""
        assert "100" not in texts.CAND_ABOUT
        assert "3–6 предложений" in texts.CAND_ABOUT

    def test_profile_edit_ask_about_has_no_stale_100(self):
        assert "100" not in texts.PROFILE_EDIT_ASK["about"]
        assert "3–6 предложений" in texts.PROFILE_EDIT_ASK["about"]


class TestCvFormatsText:
    def test_bad_format_lists_all_extensions(self):
        """Каждое расширение CV_EXTENSIONS — в тексте ошибки формата."""
        for ext in CV_EXTENSIONS:
            assert ext.lstrip(".").upper() in texts.CAND_CV_BAD_FORMAT

    def test_cand_cv_lists_all_extensions(self):
        """И в приглашении шага CV тот же список форматов."""
        for ext in CV_EXTENSIONS:
            assert ext.lstrip(".").upper() in texts.CAND_CV


class TestVacDescMin:
    async def test_99_chars_rejected(self, env):
        await set_state(env, 42, VacW.desc)
        short = "x" * (QUICK_TEXT_MIN - 1)
        await feed(env, upd(1, message=msg(short, 42, 1)))
        assert await get_state(env, 42) == VacW.desc.state  # шаг не пройден
        assert any(f"(минимум {QUICK_TEXT_MIN} символов)" in t
                   for t in [c.text for c in env.main_bot.session.calls
                             if hasattr(c, "text")])

    async def test_100_chars_accepted(self, env):
        await set_state(env, 42, VacW.desc)
        ok = "y" * QUICK_TEXT_MIN
        await feed(env, upd(1, message=msg(ok, 42, 1)))
        assert await get_state(env, 42) == VacW.contact.state
