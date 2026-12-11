"""v2.2 T5: онбординг «сначала ценность».

Быстрый старт: согласие → роли (Шаг 1/3) → уровни (2/3) → периодичность
(3/3) → минимальный профиль → сразу вакансии → предложение дополнить
анкету. Дополнение (Анкета 1/6…6/6): должность → о себе → CV → ссылки →
фото/видео → страна; каждый шаг пропускаем, «Завершить позже» сохраняет
прогресс; заполненные поля дописываются, пустые — не затирают
существующие (включая файлы), роли/уровни/периодичность не трогаются.
"""
from aiogram.methods import SendMessage

from app import repo, texts
from app.distribution import ensure_blobs
from app.handlers.candidate import CandW
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, doc_msg, msg, photo_msg, upd
from tests.test_block_a import (
    ABOUT, markup_datas, run_candidate_wizard, start_cand_extra,
)


def _sent_texts(env) -> list[str]:
    return [c.text for c in env.main_bot.session.calls
            if isinstance(c, SendMessage)]


class TestFastStart:
    async def test_consent_leads_to_roles_directly(self, env):
        """После согласия — сразу роли; имя берётся из first_name
        Telegram (до 120), шаг CandW.name пропускается."""
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(2, callback_query=cbq("cand_consent:yes", 42)))
        assert await get_state(env, 42) == CandW.roles.state
        assert texts.CAND_ROLES in _sent_texts(env)
        assert texts.CAND_NAME not in _sent_texts(env)

    async def test_steps_are_1_of_3(self, env):
        """Быстрый старт нумеруется «Шаг 1/3…3/3»."""
        await run_candidate_wizard(env)
        sent = _sent_texts(env)
        assert texts.CAND_ROLES in sent    # Шаг 1/3
        assert texts.CAND_LEVELS in sent   # Шаг 2/3
        assert texts.CAND_FREQ in sent     # Шаг 3/3
        assert not any("/10" in t for t in sent)

    async def test_minimal_profile_after_freq(self, env, sessions):
        """На fq:* профиль сохраняется минимальным: display_name из
        Telegram, контакт @username, роли/уровни/периодичность, согласие;
        страна/должность/о себе — пустые."""
        await run_candidate_wizard(env)
        await feed(env, upd(17, callback_query=cbq("fq:instant", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            assert cand.display_name == "Тест"
            assert cand.contact == "@u42"
            assert cand.roles == ["python"]
            assert cand.levels == ["middle"]
            assert cand.frequency == "instant"
            assert cand.consent_at is not None
            assert cand.title == "" and cand.about == ""
            assert cand.country == "" and cand.links == ""

    async def test_first_vacancies_then_offer(self, env):
        """После fq — первая подборка (или обещание) и одно сообщение с
        двумя кнопками: заполнить анкету / позже."""
        await run_candidate_wizard(env)
        n = len(_sent_texts(env))
        await feed(env, upd(17, callback_query=cbq("fq:instant", 42)))
        after = _sent_texts(env)[n:]
        assert any(texts.FIRST_MATCH_EMPTY.strip() in t for t in after)
        assert any(t == texts.CAND_EXTRA_OFFER for t in after)
        assert "cand_extra:start" in markup_datas(env.main_bot)
        assert "cand_extra:later" in markup_datas(env.main_bot)


class TestExtraFlow:
    async def test_later_on_offer_screen(self, env):
        """«Позже» на экране предложения — откладываем, ничего не ломаем."""
        await run_candidate_wizard(env)
        await feed(env, upd(17, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(18, callback_query=cbq("cand_extra:later", 42)))
        assert await get_state(env, 42) is None
        assert any("заполнить анкету позже" in t.lower()
                   or "анкету можно заполнить" in t.lower()
                   for t in _sent_texts(env))

    async def test_each_step_has_skip_and_later(self, env):
        """На каждом экране анкеты есть «Пропустить» и «Завершить позже»."""
        await start_cand_extra(env)
        datas = markup_datas(env.main_bot)
        assert "skip:cand_cv" in datas
        assert "skip:cand_optional" in datas
        assert "cand_extra:later" in datas
        # шаги анкеты нумеруются 1/6…6/6
        assert texts.CAND_TITLE.startswith("📝 <b>Анкета 1/6")
        assert texts.CAND_COUNTRY.startswith("📝 <b>Анкета 6/6")

    async def test_full_extra_saves_fields_and_card(self, env, sessions):
        """Полное прохождение анкеты: поля дописаны, показана карточка."""
        tgmock.download_stream(env.main_bot, b"%PDF-1.4 extra-cv\n")
        await start_cand_extra(env)
        await feed(env, upd(21, message=doc_msg(42, 21)))
        await feed(env, upd(22, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(23, callback_query=cbq("skip:cand_photo", 42)))
        await feed(env, upd(24, message=msg("Сербия", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.title == "Python Developer"
            assert cand.about == ABOUT
            assert cand.country == "Сербия"
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob == b"%PDF-1.4 extra-cv\n"
            # быстрый старт не затёрт
            assert cand.roles == ["python"]
            assert cand.frequency == "instant"
        assert texts.CAND_EXTRA_DONE in _sent_texts(env)

    async def test_skips_do_not_wipe_existing_files(self, env, sessions):
        """Пропуски не затирают уже сохранённое: фото из первого
        прохождения живёт, повторный вход с одними пропусками его не
        трогает (пустые значения set_candidate игнорирует)."""
        tgmock.download_stream(env.main_bot, b"%PDF-1.4 first\n")
        await start_cand_extra(env, title=None, about=None)
        await feed(env, upd(21, callback_query=cbq("skip:cand_optional", 42)))
        await feed(env, upd(22, callback_query=cbq("skip:cand_country", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "photo_blob", "cv_blob")
        # второе прохождение с фото и полными пропусками остального
        await feed(env, upd(23, callback_query=cbq("cand_extra:start", 42)))
        await feed(env, upd(24, callback_query=cbq("skip:cand_title", 42)))
        await feed(env, upd(25, callback_query=cbq("skip:cand_about", 42)))
        await feed(env, upd(26, callback_query=cbq("skip:cand_cv", 42)))
        await feed(env, upd(27, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(28, message=photo_msg(42, 28)))
        await feed(env, upd(29, callback_query=cbq("skip:cand_country", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.photo_file_id == "ph-file"
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_file_id == ""  # CV не загружали ни разу
            assert cand.roles == ["python"]  # быстрый старт цел

    async def test_later_mid_flow_saves_progress(self, env, sessions):
        """«Завершить позже» посреди анкеты сохраняет пройденное:
        должность дописана, состояние сброшено."""
        await run_candidate_wizard(env)
        await feed(env, upd(17, callback_query=cbq("fq:daily", 42)))
        await feed(env, upd(18, callback_query=cbq("cand_extra:start", 42)))
        await feed(env, upd(19, message=msg("QA Engineer", 42)))
        await feed(env, upd(20, callback_query=cbq("cand_extra:later", 42)))
        assert await get_state(env, 42) is None
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand.title == "QA Engineer"
            assert cand.frequency == "daily"  # не затёрто


class TestSetCandidateEmptyGuard:
    async def test_empty_values_do_not_overwrite(self, session):
        """repo.set_candidate: ""/None не затирают существующие данные."""
        await repo.upsert_user(session, 42, "u42", "Тест")
        await repo.set_candidate(
            session, 42, display_name="Анна", title="Dev",
            about="о себе", country="Россия", contact="@u42",
            roles=["python"], levels=["middle"], frequency="daily")
        # «дополнение» с пустыми полями ничего не ломает
        await repo.set_candidate(
            session, 42, title="", about="", country="", links="",
            photo_blob=None, cv_blob=None)
        cand = await repo.get_candidate(session, 42)
        assert cand.title == "Dev"
        assert cand.about == "о себе"
        assert cand.country == "Россия"
        assert cand.roles == ["python"]
        assert cand.frequency == "daily"


class TestProfileScreen:
    async def test_empty_profile_warns_and_offers_fill(self, env, sessions):
        """Анкета пустая (нет должности и «о себе») — предупреждение и
        кнопка «Заполнить анкету» на экране профиля."""
        await run_candidate_wizard(env)
        await feed(env, upd(17, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(18, message=msg("/profile", 42)))
        assert any(texts.CAND_PROFILE_EMPTY_WARN in t
                   for t in _sent_texts(env))
        assert "cand_extra:start" in markup_datas(env.main_bot)

    async def test_filled_profile_no_warn(self, env, sessions):
        """Заполненная анкета — ни предупреждения, ни лишней кнопки."""
        tgmock.download_stream(env.main_bot, b"%PDF-1.4 ok\n")
        await start_cand_extra(env)
        await feed(env, upd(21, message=doc_msg(42, 21)))
        await feed(env, upd(22, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(23, callback_query=cbq("skip:cand_photo", 42)))
        await feed(env, upd(24, message=msg("Россия", 42)))
        n_before = len(env.main_bot.session.calls)
        await feed(env, upd(25, message=msg("/profile", 42)))
        assert not any(texts.CAND_PROFILE_EMPTY_WARN in t
                       for t in _sent_texts(env))
        # кнопки «Заполнить анкету» на ЭКРАНЕ профиля нет — только поля
        kbs = [c.reply_markup for c in env.main_bot.session.calls[n_before:]
               if isinstance(c, SendMessage) and c.reply_markup
               and hasattr(c.reply_markup, "inline_keyboard")]
        datas = {b.callback_data for kb in kbs
                 for row in kb.inline_keyboard for b in row}
        assert "cand_extra:start" not in datas
