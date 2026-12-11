"""Команды не «съедаются» визардами (Dispatcher.feed_update + моки)."""

from app import repo, texts
from app.handlers.candidate import CandW
from app.handlers.recruiter import RecW, Search, VacW
from tests import tgmock
from tests.conftest import feed, get_state, set_state
from tests.tgmock import doc_msg, msg, photo_msg, upd


async def answer_texts(env):
    return tgmock.sent_texts(env.main_bot)


class TestGlobalCommands:
    async def test_start_clears_wizard_state(self, env):
        await set_state(env, 42, CandW.name, {"name": "черновик"})
        await feed(env, upd(1, message=msg("/start", 42)))
        assert await get_state(env, 42) is None
        assert texts.ROLE_CHOICE in "\n".join(await answer_texts(env))

    async def test_menu_clears_wizard_state(self, env):
        await set_state(env, 42, RecW.company)
        await feed(env, upd(1, message=msg("/menu", 42)))
        assert await get_state(env, 42) is None
        # у пользователя 42 профилей нет — меню показывает выбор роли
        assert texts.ROLE_CHOICE in "\n".join(await answer_texts(env))

    async def test_cancel_clears_and_answers(self, env):
        await set_state(env, 42, CandW.title)
        await feed(env, upd(1, message=msg("/cancel", 42)))
        assert await get_state(env, 42) is None
        assert texts.CANCELLED in await answer_texts(env)

    async def test_commands_work_outside_wizards_too(self, env):
        await feed(env, upd(1, message=msg("/help", 42)))
        assert any("/vacancies" in t for t in await answer_texts(env))


class TestWizardCommandProtection:
    async def test_command_not_saved_as_name(self, env):
        await set_state(env, 42, CandW.name)
        await feed(env, upd(1, message=msg("/vacancies", 42)))
        # состояние не сменилось, команда не записалась как имя
        assert await get_state(env, 42) == CandW.name.state
        fsm = await set_state(env, 42, None)
        assert "name" not in await fsm.get_data()

    async def test_text_still_saved_as_name(self, env):
        await set_state(env, 42, CandW.name)
        await feed(env, upd(1, message=msg("Анна Ковалёва", 42)))
        assert await get_state(env, 42) == CandW.title.state
        fsm = await set_state(env, 42, None)
        assert (await fsm.get_data())["name"] == "Анна Ковалёва"

    async def test_unknown_command_does_not_advance_recruiter_wizard(self, env):
        await set_state(env, 42, RecW.name)
        await feed(env, upd(1, message=msg("/favorites", 42)))
        assert await get_state(env, 42) == RecW.name.state

    async def test_post_after_search_starts_new_wizard(self, env, sessions):
        """Состояние Search.results не считается визардом: поиск → /post
        стартует анкету вакансии, а не отвечает «сначала завершите анкету»."""
        async with sessions() as s:
            await repo.set_recruiter(s, 42, display_name="Натан",
                                     company="ACME", contact="@natan_hr")
            await s.commit()
        await set_state(env, 42, Search.results, {"result_ids": [7], "offset": 0})
        await feed(env, upd(1, message=msg("/post", 42)))
        # C1: сначала выбор способа публикации
        assert await get_state(env, 42) == VacW.mode.state
        assert texts.VAC_MODE in await answer_texts(env)

    async def test_search_restart_from_results(self, env, sessions):
        """При активном поиске /search просто начинает новый."""
        async with sessions() as s:
            await repo.set_recruiter(s, 42, display_name="Натан", contact="@n")
            await s.commit()
        await set_state(env, 42, Search.results, {"result_ids": [7], "offset": 0})
        await feed(env, upd(1, message=msg("/search", 42)))
        assert await get_state(env, 42) == Search.query.state

    async def test_photo_at_name_step_gets_hint(self, env):
        await set_state(env, 42, CandW.name)
        await feed(env, upd(1, message=photo_msg(42)))
        assert texts.NEED_TEXT in await answer_texts(env)
        assert await get_state(env, 42) == CandW.name.state

    async def test_document_at_about_step_gets_hint(self, env):
        await set_state(env, 42, CandW.about)
        await feed(env, upd(1, message=doc_msg(42)))
        assert texts.NEED_TEXT in await answer_texts(env)


class TestSkip:
    async def test_skip_alias_advances_links_step(self, env):
        await set_state(env, 42, CandW.links)
        await feed(env, upd(1, message=msg("/skip", 42)))
        assert await get_state(env, 42) == CandW.photo.state
        # шаг «фото» шлёт кнопку «Пропустить»
        assert any(m is not None for m in tgmock.sent_markups(env.main_bot))

    async def test_text_saved_on_links_step(self, env):
        await set_state(env, 42, CandW.links)
        await feed(env, upd(1, message=msg("https://linkedin.com/in/anna", 42)))
        fsm = await set_state(env, 42, None)
        assert (await fsm.get_data())["links"] == "https://linkedin.com/in/anna"

    async def test_skip_button_callback_advances_photo_step(self, env):
        """v2.2 T5: после фото (в дополнении анкеты) идёт страна — роли
        выбираются раньше, в быстром старте."""
        await set_state(env, 42, CandW.photo)
        await feed(env, upd(1, callback_query=tgmock.cbq("skip:cand_photo", 42)))
        assert await get_state(env, 42) == CandW.country.state

    async def test_skip_button_callback_recruiter_company(self, env):
        await set_state(env, 42, RecW.company)
        await feed(env, upd(1, callback_query=tgmock.cbq("skip:rec_company", 42)))
        assert await get_state(env, 42) == RecW.about.state

    async def test_skip_button_callback_vacancy_salary(self, env):
        await set_state(env, 42, VacW.salary)
        await feed(env, upd(1, callback_query=tgmock.cbq("skip:vac_salary", 42)))
        assert await get_state(env, 42) == VacW.location.state
