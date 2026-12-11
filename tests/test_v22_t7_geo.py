"""v2.2 T7: гео-фильтр подбора — страна кандидата учитывается.

app/geo.py: словарь 34 стран (ISO-2 → алиасы: названия и города),
countries_in по границам слов (короткие алиасы — точная форма и регистр),
country_code — самое раннее вхождение. Колонки country_code/geo_mode,
бэкфилл, клавиатура топ-8 стран, тумблер в настройках, правило в
match_candidate (до want_all, remote не отсекается, неизвестная локация
не отсекается).
"""
import pytest

from app import repo
from app.db import backfill_country_codes
from app.geo import COUNTRIES, country_code, countries_in
from app.handlers.candidate import CandW
from app.keyboards import GEO_COUNTRY_NAMES, country_kb
from app.roles import match_candidate
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd
from tests.test_block_a import markup_datas, start_cand_extra


class TestCountriesIn:
    """countries_in: города, страны, несколько стран, пусто, регистры."""

    @pytest.mark.parametrize("text,expected", [
        # город → страна (именительный падеж — как в локациях вакансий)
        ("Локация: Лимассол", {"cy"}),
        ("Москва, гибрид", {"ru"}),
        ("Работа в Алматы", {"kz"}),
        ("Белград / Нови-Сад", {"rs"}),
        ("relocation to Bali", {"id"}),
        # страна целиком, ru/en, любой регистр
        ("Сербия", {"rs"}),
        ("serbia", {"rs"}),
        ("Turkey, Antalya", {"tr"}),
        ("Германия или Польша", {"de", "pl"}),
        # несколько стран «Кипр / Мальта»
        ("Кипр / Мальта", {"cy", "mt"}),
        ("Cyprus or Malta", {"cy", "mt"}),
        # пусто / без стран
        ("", set()),
        ("Полностью удалённо", set()),
        ("релокация не важна", set()),
        # короткие алиасы — точная форма и регистр
        ("Работа в РФ", {"ru"}),
        ("работа в рф", set()),          # нижний регистр — не матчится
        (" relocate to UK", {"gb"}),
        ("uk", set()),                    # нижний регистр — не матчится
        ("US only", {"us"}),
        ("contact us", set()),            # «us» в нижнем регистре — мимо
        ("США, Нью-Йорк", {"us"}),
        ("ОАЭ, Дубай", {"ae"}),
        # границы слов: внутри/склонения не матчатся (как _B/_E в scam.py)
        ("Индонезия", {"id"}),            # но не «in» (внутри слова)
        ("Moscow-city", {"ru"}),
        ("в Лимассоле", set()),           # склонение — не точная форма
        ("неделя в Сербии", set()),       # склонение — не точная форма
    ])
    def test_examples(self, text, expected):
        assert countries_in(text) == expected, text

    def test_country_code_earliest(self):
        """country_code — страна с самым ранним вхождением."""
        assert country_code("Кипр / Мальта") == "cy"
        assert country_code("Мальта / Кипр") == "mt"
        assert country_code("удалённо, офис: Белград") == "rs"
        assert country_code("Лимассол, Кипр") == "cy"
        assert country_code("") == ""
        assert country_code("нигде не сказано") == ""

    def test_dictionary_size(self):
        """Не меньше 30 стран; обязательные коды на месте."""
        assert len(COUNTRIES) >= 30
        for code in ("ru", "ua", "by", "kz", "ge", "am", "az", "uz", "kg",
                     "md", "rs", "me", "tr", "ae", "cy", "mt", "pl", "cz",
                     "de", "es", "pt", "bg", "ro", "hu", "lt", "lv", "ee",
                     "th", "id", "vn", "ph", "in", "us", "gb"):
            assert code in COUNTRIES, code
            assert COUNTRIES[code], code

    def test_ru_aliases(self):
        assert "РФ" in COUNTRIES["ru"]
        assert "Москва" in COUNTRIES["ru"]
        assert "СПб" in COUNTRIES["ru"]


class TestMatchCandidateGeo:
    """Таблица кейсов правила гео в match_candidate."""

    MATCH = dict(cand_roles=["python"], cand_levels=["middle"],
                 want_all=False, vac_roles=["python"], vac_grade="middle")

    def _m(self, **kw):
        args = {**self.MATCH, **kw}
        return match_candidate(**args)

    def test_remote_passes_foreign_location(self):
        """Удалённая вакансия с чужой страной проходит."""
        assert self._m(geo_mode="country_remote", cand_country="kz",
                       vac_format="Remote", vac_location="Кипр") is True

    def test_unknown_location_passes(self):
        """Локация неизвестна — не отсекаем."""
        assert self._m(geo_mode="country_remote", cand_country="kz",
                       vac_format="Onsite", vac_location="") is True
        assert self._m(geo_mode="country_remote", cand_country="kz",
                       vac_format="Onsite", vac_location="планета Земля") is True

    def test_own_country_passes(self):
        assert self._m(geo_mode="country_remote", cand_country="kz",
                       vac_format="Onsite", vac_location="Алматы") is True

    def test_foreign_country_cut(self):
        """«Кипр» не летит кандидату из Казахстана (не remote)."""
        assert self._m(geo_mode="country_remote", cand_country="kz",
                       vac_format="Onsite", vac_location="Кипр") is False
        assert self._m(geo_mode="country_remote", cand_country="kz",
                       vac_format="Hybrid", vac_location="Лимассол") is False

    def test_own_city_passes(self):
        """Город своей страны в локации — проходит."""
        assert self._m(geo_mode="country_remote", cand_country="cy",
                       vac_format="Onsite", vac_location="Лимассол") is True

    def test_unknown_format_foreign_cut(self):
        """Формат вакансии не указан — чужая страна отсекает."""
        assert self._m(geo_mode="country_remote", cand_country="kz",
                       vac_format="", vac_location="Кипр") is False

    def test_want_all_with_geo_cut(self):
        """want_all не отменяет гео (фильтр до want_all)."""
        assert self._m(want_all=True, geo_mode="country_remote",
                       cand_country="kz", vac_format="Onsite",
                       vac_location="Кипр") is False
        # но remote или своя страна — проходит
        assert self._m(want_all=True, geo_mode="country_remote",
                       cand_country="kz", vac_format="Remote",
                       vac_location="Кипр") is True

    def test_any_mode_ignores_geo(self):
        """geo_mode=any — гео не действует (дефолт)."""
        assert self._m(geo_mode="any", cand_country="kz",
                       vac_format="Onsite", vac_location="Кипр") is True

    def test_no_country_ignores_geo(self):
        """Страна анкеты не определена — не отсекаем."""
        assert self._m(geo_mode="country_remote", cand_country="",
                       vac_format="Onsite", vac_location="Кипр") is True

    def test_defaults_do_not_change(self):
        """Без новых аргументов поведение прежнее (гео выключен)."""
        assert self._m() is True
        assert self._m(vac_roles=["java"]) is False


class TestBackfill:
    async def test_backfill_fills_codes(self, sessions, engine):
        """Старые анкеты с заполненным country получают ISO-коды."""
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.upsert_user(s, 43, "u43")
            await repo.upsert_user(s, 44, "u44")
            await repo.set_candidate(s, 42, display_name="А", country="Россия")
            await repo.set_candidate(s, 43, display_name="Б", country="Кипр")
            await repo.set_candidate(s, 44, display_name="В", country="Атлантида")
            await s.commit()
        updated = await backfill_country_codes(engine)
        assert updated == 2
        async with sessions() as s:
            assert (await repo.get_candidate(s, 42)).country_code == "ru"
            assert (await repo.get_candidate(s, 43)).country_code == "cy"
            # нераспознанная страна остаётся пустой — повтор на следующем старте
            assert (await repo.get_candidate(s, 44)).country_code == ""
        # идемпотентно: второй проход ничего не меняет
        assert await backfill_country_codes(engine) == 0


class TestCountryKeyboard:
    def test_keyboard_buttons(self):
        """Топ-8 стран кнопками + «Другая» + «Пропустить»/«Завершить позже»."""
        datas = {b.callback_data for row in country_kb().inline_keyboard
                 for b in row}
        for code in GEO_COUNTRY_NAMES:
            assert f"cgeo:{code}" in datas, code
        assert "cgeo:other" in datas
        assert "skip:cand_country" in datas
        assert "cand_extra:later" in datas

    async def test_button_pick_finalizes(self, env, sessions):
        """Кнопка страны завершает анкету: страна и код в профиле."""
        await start_cand_extra(env)
        await feed(env, upd(21, callback_query=cbq("skip:cand_cv", 42)))
        await feed(env, upd(22, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(23, callback_query=cbq("skip:cand_photo", 42)))
        assert await get_state(env, 42) == CandW.country.state
        await feed(env, upd(24, callback_query=cbq("cgeo:kz", 42)))
        assert await get_state(env, 42) is None
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.country == "Казахстан"
            assert cand.country_code == "kz"

    async def test_other_button_asks_text(self, env):
        """«Другая страна» — свободный ввод текстом."""
        await start_cand_extra(env)
        await feed(env, upd(21, callback_query=cbq("skip:cand_cv", 42)))
        await feed(env, upd(22, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(23, callback_query=cbq("skip:cand_photo", 42)))
        await feed(env, upd(24, callback_query=cbq("cgeo:other", 42)))
        assert await get_state(env, 42) == CandW.country.state
        assert any("Напишите вашу страну" in t
                   for t in tgmock.sent_texts(env.main_bot))
        await feed(env, upd(25, message=msg("Польша", 42)))
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.country == "Польша"
            assert cand.country_code == "pl"

    async def test_country_kb_shown_at_step(self, env):
        """Экран шага страны несёт клавиатуру топ-8."""
        await start_cand_extra(env)
        await feed(env, upd(21, callback_query=cbq("skip:cand_cv", 42)))
        await feed(env, upd(22, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(23, callback_query=cbq("skip:cand_photo", 42)))
        assert "cgeo:ru" in markup_datas(env.main_bot)


class TestGeoToggle:
    async def _cand(self, sessions, country="Казахстан", code="kz"):
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_candidate(s, 42, display_name="А",
                                     country=country, country_code=code)
            await s.commit()

    async def test_toggle_switches_mode(self, env, sessions):
        await self._cand(sessions)
        # настройки кнопкой reply-клавиатуры (сообщение, не edit)
        await feed(env, upd(1, message=msg("⚙️ Настройки", 42)))
        assert "geo:toggle" in markup_datas(env.main_bot)
        # любая страна → моя страна + удалёнка
        await feed(env, upd(2, callback_query=cbq("geo:toggle", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.geo_mode == "country_remote"
        # экран перерисовался с новым режимом (safe_edit — EditMessageText)
        from aiogram.methods import EditMessageText
        await feed(env, upd(3, callback_query=cbq("settings:open", 42)))
        edited = [c.text or "" for c in tgmock.calls_of(
            env.main_bot, EditMessageText)]
        assert any("📍 Гео: моя страна + удалёнка" in t for t in edited)
        assert any(b.callback_data == "geo:toggle"
                   for kb in tgmock.sent_markups(env.main_bot)
                   if hasattr(kb, "inline_keyboard")
                   for row in kb.inline_keyboard for b in row
                   if b.text == "📍 Гео: любая страна")
        # и обратно
        await feed(env, upd(4, callback_query=cbq("geo:toggle", 42)))
        async with sessions() as s:
            assert (await repo.get_candidate(s, 42)).geo_mode == "any"

    async def test_toggle_without_country_alerts(self, env, sessions):
        """Страны в анкете нет — alert вместо переключения."""
        from aiogram.methods import AnswerCallbackQuery

        await self._cand(sessions, country="", code="")
        await feed(env, upd(1, message=msg("⚙️ Настройки", 42)))
        await feed(env, upd(2, callback_query=cbq("geo:toggle", 42)))
        alerts = [c.text or "" for c in tgmock.calls_of(
            env.main_bot, AnswerCallbackQuery)]
        assert any("Укажите страну в анкете" in t for t in alerts)
        async with sessions() as s:
            assert (await repo.get_candidate(s, 42)).geo_mode == "any"


class TestInstantPlumbing:
    async def test_instant_candidate_carries_geo(self, sessions):
        """candidates_for_instant выбирает geo_mode/country_code."""
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_candidate(s, 42, display_name="А",
                                     country="Казахстан", country_code="kz",
                                     roles=["python"], levels=["middle"],
                                     frequency="instant",
                                     geo_mode="country_remote")
            await s.commit()
        async with sessions() as s:
            cands = await repo.candidates_for_instant(s)
        assert len(cands) == 1
        assert cands[0].geo_mode == "country_remote"
        assert cands[0].country_code == "kz"

    async def test_candidate_matches_geo_cut(self, sessions):
        """candidate_matches прогоняет локацию вакансии через гео."""
        from tests.test_repo import make_pv

        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_candidate(s, 42, display_name="А",
                                     country="Кипр", country_code="cy",
                                     roles=["python"], levels=["middle"],
                                     want_all=True, geo_mode="country_remote")
            v_on = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:g/1"))
            v_on.work_format = "Onsite"
            v_on.location = "Лимассол"   # свой город (Кипр)
            v_off = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:g/2"))
            v_off.work_format = "Onsite"
            v_off.location = "Алматы"     # чужая страна
            cand = await repo.get_candidate(s, 42)
            assert repo.candidate_matches(cand, v_on) is True    # своя
            assert repo.candidate_matches(cand, v_off) is False  # чужая
            await s.commit()
