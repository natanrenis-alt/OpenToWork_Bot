"""Блок C (v1.4): фильтры кандидата — формат работы и «только с зарплатой».

Схема: candidate_profiles.work_formats (JSON, слаги remote/hybrid/onsite,
пусто = любой) + only_with_salary. Матчинг: формат и зарплата проверяются
ПЕРВЫМИ — до want_all (явный выбор пользователя). UI: две кнопки в
настройках, мультивыбор форматов на месте (safe_edit).
"""
from app import repo
from app.distribution import instant_delivery_tick
from app.roles import FORMAT_SLUGS, FORMAT_TITLES, match_candidate
from tests.conftest import feed
from tests.tgmock import cbq, upd
from tests.test_block_a import run_candidate_wizard
from tests.test_fanout import _fast_ctx
from tests.test_repo import make_pv

# ---------------------------------------------------------------- матчинг: таблица


class TestMatchFormats:
    """match_candidate: новые keyword-аргументы (старые вызовы не меняются)."""

    def test_empty_formats_pass_everything(self):
        for vac_fmt in ("Remote", "Hybrid", "Onsite", "Global Remote", ""):
            assert match_candidate(
                ["python"], ["senior"], False, ["python"], "senior",
                cand_formats=[], vac_format=vac_fmt), vac_fmt
            assert match_candidate(
                ["python"], ["senior"], False, ["python"], "senior",
                vac_format=vac_fmt), vac_fmt  # None = фильтра нет

    def test_remote_passes_global_remote(self):
        assert match_candidate(
            ["python"], ["senior"], False, ["python"], "senior",
            cand_formats=["remote"], vac_format="Global Remote")

    def test_remote_cuts_onsite(self):
        assert not match_candidate(
            ["python"], ["senior"], False, ["python"], "senior",
            cand_formats=["remote"], vac_format="Onsite")

    def test_remote_passes_unknown_format(self):
        # формат вакансии не распознан — не отсекаем (как с грейдом)
        assert match_candidate(
            ["python"], ["senior"], False, ["python"], "senior",
            cand_formats=["remote"], vac_format="")

    def test_formats_act_even_with_want_all(self):
        assert not match_candidate(
            [], [], True, ["qa"], "junior",
            cand_formats=["remote"], vac_format="Onsite")
        assert match_candidate(
            [], [], True, ["qa"], "junior",
            cand_formats=["remote"], vac_format="Remote")

    def test_hybrid_and_onsite_slugs(self):
        assert match_candidate(["python"], [], False, ["python"], "",
                               cand_formats=["hybrid"], vac_format="Hybrid")
        assert not match_candidate(["python"], [], False, ["python"], "",
                                   cand_formats=["hybrid"], vac_format="Remote")
        assert match_candidate(["python"], [], False, ["python"], "",
                               cand_formats=["onsite", "remote"],
                               vac_format="Onsite")

    def test_salary_filter_cuts_empty_salary(self):
        assert not match_candidate(
            ["python"], ["senior"], False, ["python"], "senior",
            only_with_salary=True, vac_salary="")
        assert not match_candidate(
            ["python"], ["senior"], False, ["python"], "senior",
            only_with_salary=True, vac_salary="   ")
        assert match_candidate(
            ["python"], ["senior"], False, ["python"], "senior",
            only_with_salary=True, vac_salary="$3000-5000")
        # выключенный фильтр пропускает пустую зарплату
        assert match_candidate(
            ["python"], ["senior"], False, ["python"], "senior",
            only_with_salary=False, vac_salary="")

    def test_salary_filter_acts_even_with_want_all(self):
        assert not match_candidate([], [], True, ["qa"], "",
                                   only_with_salary=True, vac_salary="")

    def test_format_salary_and_roles_combined(self):
        # формат подходит, зарплата есть, но роли не пересекаются — False
        assert not match_candidate(
            ["python"], ["senior"], False, ["qa"], "senior",
            cand_formats=["remote"], vac_format="Remote",
            only_with_salary=True, vac_salary="100$")

    def test_slugs_dicts(self):
        assert FORMAT_SLUGS["Global Remote"] == "remote"
        assert set(FORMAT_TITLES) == {"remote", "hybrid", "onsite"}


class TestRepoCandidateMatches:
    async def test_candidate_matches_passes_filters(self, session):
        """repo.candidate_matches прокидывает work_formats/only_with_salary
        из профиля и work_format/salary из вакансии."""
        await repo.upsert_user(session, 42, "u42")
        cand = await repo.set_candidate(
            session, 42, roles=["python"], levels=["senior"],
            work_formats=["remote"], only_with_salary=True)
        v_ok = await repo.insert_parsed_vacancy(session, make_pv())
        v_ok.work_format, v_ok.salary = "Remote", "3000$"
        v_onsite = await repo.insert_parsed_vacancy(
            session, make_pv(external_id="tg:c/2", title="Onsite Python Job"))
        v_onsite.work_format = "Onsite"
        v_nosalary = await repo.insert_parsed_vacancy(
            session, make_pv(external_id="tg:c/3", title="No Salary Python Job"))
        v_nosalary.work_format = "Remote"
        v_nosalary.salary = ""
        await session.flush()
        assert repo.candidate_matches(cand, v_ok)
        assert not repo.candidate_matches(cand, v_onsite)
        assert not repo.candidate_matches(cand, v_nosalary)


# ---------------------------------------------------------------- UI настроек

def _settings_buttons(env) -> list[str]:
    """Тексты кнопок последней отправленной inline-клавиатуры."""
    from aiogram.methods import EditMessageText, SendMessage
    calls = ([c for c in env.main_bot.session.calls
              if isinstance(c, SendMessage) and c.reply_markup]
             + [c for c in env.main_bot.session.calls
                if isinstance(c, EditMessageText) and c.reply_markup])
    return [b.text for row in calls[-1].reply_markup.inline_keyboard
            for b in row]


class TestSettingsUI:
    async def test_salary_toggle_flips_flag_and_label(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, callback_query=cbq("settings:open", 42)))
        assert any("Только с зарплатой: ВЫКЛ" in b
                   for b in _settings_buttons(env))
        await feed(env, upd(20, callback_query=cbq("salary:toggle", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).only_with_salary is True
        assert any("Только с зарплатой: ВКЛ" in b
                   for b in _settings_buttons(env))
        await feed(env, upd(21, callback_query=cbq("salary:toggle", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).only_with_salary is False

    async def test_format_selection_saved(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, callback_query=cbq("settings:open", 42)))
        assert any("Формат: любой" in b for b in _settings_buttons(env))
        # экран мультивыбора
        await feed(env, upd(20, callback_query=cbq("settings:fmt", 42)))
        assert any("Удалёнка" in b for b in _settings_buttons(env))
        # выбрали remote и hybrid
        await feed(env, upd(21, callback_query=cbq("cf:remote", 42)))
        await feed(env, upd(22, callback_query=cbq("cf:hybrid", 42)))
        # «Готово» — сохранение и возврат на настройки
        await feed(env, upd(23, callback_query=cbq("cfdone", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).work_formats == [
                "hybrid", "remote"]
        assert any("Формат: 🔀 Гибрид · 🏠 Удалёнка" in b
                   for b in _settings_buttons(env))

    async def test_format_any_clears_selection(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, callback_query=cbq("settings:fmt", 42)))
        await feed(env, upd(20, callback_query=cbq("cf:onsite", 42)))
        await feed(env, upd(21, callback_query=cbq("cf:any", 42)))
        await feed(env, upd(22, callback_query=cbq("cfdone", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).work_formats == []
        assert any("Формат: любой" in b for b in _settings_buttons(env))

    async def test_no_candidate_guards(self, env):
        # профилей нет: тогглы отвечают алертом, ничего не падает
        from aiogram.methods import AnswerCallbackQuery

        await feed(env, upd(1, callback_query=cbq("salary:toggle", 42)))
        answers = [c.text for c in env.main_bot.session.calls
                   if isinstance(c, AnswerCallbackQuery)]
        assert any("Профиля кандидата" in t for t in answers)


# ---------------------------------------------------------------- мгновенная доставка

class TestInstantDeliveryFiltered:
    async def test_filtered_vacancy_not_delivered(self, env):
        """instant_delivery_tick не доставляет вакансию, отсечённую
        фильтром формата (даже при want_all)."""
        async with env.sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_candidate(
                s, 42, title="Dev", about="x", roles=["python"],
                levels=["senior"], frequency="instant", want_all=True,
                work_formats=["remote"])
            ok = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:fmt/1", title="Remote Python Job"))
            ok.work_format = "Remote"
            onsite = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:fmt/2", title="Onsite Python Job"))
            onsite.work_format = "Onsite"
            await repo.decide_vacancy(s, ok.id, True, 1)
            await repo.decide_vacancy(s, onsite.id, True, 1)
            await s.commit()
        ctx = _fast_ctx(env)
        delivered = await instant_delivery_tick(ctx)
        assert delivered == 1
        async with env.sessions() as s:
            sent = await repo.sent_ids(s, 42, [ok.id, onsite.id])
            assert sent == {ok.id}

    async def test_salary_filtered_vacancy_not_delivered(self, env):
        async with env.sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_candidate(
                s, 42, title="Dev", about="x", roles=["python"],
                levels=["senior"], frequency="instant",
                only_with_salary=True)
            with_salary = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:sal/1", title="Paid Python Job"))
            with_salary.salary = "3000$"
            without = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:sal/2", title="Free Python Job"))
            without.salary = ""
            await repo.decide_vacancy(s, with_salary.id, True, 1)
            await repo.decide_vacancy(s, without.id, True, 1)
            await s.commit()
        ctx = _fast_ctx(env)
        assert await instant_delivery_tick(ctx) == 1
        async with env.sessions() as s:
            sent = await repo.sent_ids(s, 42, [with_salary.id, without.id])
            assert sent == {with_salary.id}
