"""P0-3: меню по профилям, post:start, role:both, set_my_commands."""
from aiogram.methods import SetMyCommands

from app import repo, texts
from app.handlers.candidate import CandW
from app.handlers.recruiter import RecW, VacW
from app.keyboards import main_menu_kb
from app.runner import BOT_COMMANDS, setup_bot_commands
from tests import tgmock
from tests.conftest import feed, get_state, set_state
from tests.test_block_a import markup_datas
from tests.tgmock import cbq, msg, upd

ABOUT = ("Опыт 4 года: ведение партнёров, аналитика, отчётность и командная работа "
         "ежедневно. Знала Python, SQL и Excel, готова к удалёнке и гибкому графику.")


def datas(kb) -> list[str]:
    return [b.callback_data for row in kb.inline_keyboard for b in row]


class TestMainMenuByProfiles:
    def test_candidate_only(self):
        kb = main_menu_kb(has_cand=True, has_rec=False, is_admin=False)
        assert "vac:0" in datas(kb)
        assert "post:start" not in datas(kb)   # раньше не было вакансий рекрутера
        assert "search:start" not in datas(kb)  # у кандидата не должно быть поиска

    def test_recruiter_only(self):
        kb = main_menu_kb(has_cand=False, has_rec=True, is_admin=False)
        for data in ("post:start", "search:start", "fav:0", "myvac:open"):
            assert data in datas(kb)
        assert "vac:0" not in datas(kb)

    def test_both_profiles(self):
        kb = main_menu_kb(has_cand=True, has_rec=True, is_admin=False)
        assert {"vac:0", "post:start", "search:start", "fav:0"} <= set(datas(kb))

    def test_admin_row(self):
        kb = main_menu_kb(has_cand=False, has_rec=False, is_admin=True)
        assert "adm:panel" in datas(kb)


class TestPostStart:
    async def test_without_recruiter_starts_recruiter_wizard(self, env):
        await feed(env, upd(1, callback_query=cbq("post:start", 42)))
        assert await get_state(env, 42) == RecW.name.state
        assert texts.REC_NAME in "\n".join(tgmock.sent_texts(env.main_bot))

    async def test_with_recruiter_starts_vacancy_wizard(self, env, sessions):
        async with sessions() as s:
            await repo.set_recruiter(s, 42, display_name="Натан",
                                     company="ACME", contact="@natan_hr")
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("post:start", 42)))
        # C1: сначала выбор способа публикации
        assert await get_state(env, 42) == VacW.mode.state
        assert texts.VAC_MODE in "\n".join(tgmock.sent_texts(env.main_bot))

    async def test_post_start_busy_guard(self, env):
        await set_state(env, 42, CandW.name)
        await feed(env, upd(1, callback_query=cbq("post:start", 42)))
        assert await get_state(env, 42) == CandW.name.state
        assert texts.WIZARD_BUSY in "\n".join(tgmock.sent_texts(env.main_bot))


class TestRoleBoth:
    async def test_both_creates_two_profiles_sequentially(self, env):
        # v2.2 T5: «оба профиля» → согласие → быстрый старт (роли/уровни/
        # периодичность) → сразу визард рекрутера; предложение анкеты
        # кандидата покажет финал визарда рекрутера
        await feed(env, upd(1, callback_query=cbq("role:both", 42)))
        assert await get_state(env, 42) == CandW.consent.state
        await feed(env, upd(2, callback_query=cbq("cand_consent:yes", 42)))
        assert await get_state(env, 42) == CandW.roles.state  # быстрый старт
        await feed(env, upd(13, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(14, callback_query=cbq("crdone", 42)))
        await feed(env, upd(15, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(16, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(17, callback_query=cbq("fq:instant", 42)))
        # кандидат создан (минимально), но вместо меню — визард рекрутера
        assert await get_state(env, 42) == RecW.name.state
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert texts.REC_NAME in joined
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None and cand.roles == ["python"]
            assert cand.title == ""  # анкета пока пустая — предложат после
            assert await repo.get_recruiter(s, 42) is None

    async def test_recruiter_wizard_finish_offers_cand_extra(self, env):
        """v2.2 T5: после визарда рекрутера (ветка both) кандидату с пустой
        анкетой показываются вакансии + предложение заполнить её."""
        await feed(env, upd(1, callback_query=cbq("role:both", 42)))
        await feed(env, upd(2, callback_query=cbq("cand_consent:yes", 42)))
        await feed(env, upd(13, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(14, callback_query=cbq("crdone", 42)))
        await feed(env, upd(15, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(16, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(17, callback_query=cbq("fq:instant", 42)))
        # визард рекрутера до конца
        for i, step in enumerate((msg("Рек Рутер", 42), msg("Rec Corp", 42),
                                  msg(ABOUT, 42), msg("@recruiter", 42)), 20):
            await feed(env, upd(i, message=step))
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        assert texts.CAND_EXTRA_OFFER in joined
        assert "cand_extra:start" in markup_datas(env.main_bot)
        assert "cand_extra:later" in markup_datas(env.main_bot)

    async def test_single_candidate_role_still_offers_switch(self, env):
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        # перепрыгиваем в конец быстрого старта (Шаг 3/3 — периодичность)
        await set_state(env, 42, CandW.freq, {"name": "A", "sel_roles": ["python"],
                                              "sel_levels": ["middle"]})
        await feed(env, upd(3, callback_query=cbq("fq:daily", 42)))
        assert await get_state(env, 42) is None
        joined = "\n".join(tgmock.sent_texts(env.main_bot))
        # v2.2 T5: вместо подсказки про рекрутера — предложение анкеты
        assert texts.CAND_EXTRA_OFFER in joined
        assert "cand_extra:start" in markup_datas(env.main_bot)


class TestBotCommands:
    async def test_setup_bot_commands_registers_menu(self, env):
        await setup_bot_commands(env.main_bot)
        calls = tgmock.calls_of(env.main_bot, SetMyCommands)
        assert len(calls) == 1
        assert [c.command for c in calls[0].commands] == [
            c for c, _ in BOT_COMMANDS]
        assert len(BOT_COMMANDS) == 13  # v2.2 T8: +/subs (до: /liked v1.7, /find v1.7, /privacy T5, /profile B1)
