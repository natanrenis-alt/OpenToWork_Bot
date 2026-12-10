"""БЛОК B (новое ТЗ): профили — редактирование, удаление, онбординг.

B1 — /profile + редактирование полей + удаление; B2 — шаги /10,
необязательный CV с проверкой формата, первая подборка; B3 — валидация
контактов normalize_tg_contact; B4 — предупреждение о пустом контакте.
"""
from app import repo, texts
from app.distribution import ensure_blobs
from app.handlers.candidate import CandW
from app.parsing import normalize_tg_contact
from tests import tgmock
from tests.conftest import feed, get_state, set_state
from tests.tgmock import cbq, doc_msg, msg, photo_msg, upd
from tests.test_block_a import ABOUT, run_candidate_wizard

ABOUT2 = ("Опытный Python-разработчик: FastAPI, PostgreSQL, Docker. "
          "Ищу удалённую команду с сильной инженерной культурой и "
          "человеческими дедлайнами, готов к собеседованиям.")


def _flat_kb(env) -> list[str]:
    """Тексты кнопок последней inline-клавиатуры."""
    from aiogram.methods import SendMessage
    kb = [c.reply_markup for c in
          tgmock.calls_of(env.main_bot, SendMessage) if c.reply_markup]
    return [b.text for row in kb[-1].inline_keyboard for b in row] if kb else []


# ---------------------------------------------------------------- B3: normalize_tg_contact

class TestNormalizeTgContact:
    def test_valid_formats(self):
        for raw in ("@anna_hr", "anna_hr", "t.me/anna_hr",
                    "https://t.me/anna_hr", "telegram.me/anna_hr"):
            assert normalize_tg_contact(raw) == (
                "anna_hr", "https://t.me/anna_hr"), raw

    def test_garbage_returns_none(self):
        for raw in ("", "   ", "@x", "x", "абракадабра", "https://example.com",
                    "http://t.me/", "@анна_эчар", "t.me/anna_hr/jobs",
                    "a" * 40, "1anna"):
            assert normalize_tg_contact(raw) is None, raw

    def test_min_username_length(self):
        # минимум 5 символов после первой буквы (правила Telegram)
        assert normalize_tg_contact("@abcd") is None
        assert normalize_tg_contact("@abcde") == ("abcde", "https://t.me/abcde")


# ---------------------------------------------------------------- B1: /profile и редактирование

class TestProfileCommand:
    async def test_profile_shows_cards_and_edit_kb(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, message=msg("/profile", 42)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any("Ваш профиль" in t for t in sent)
        buttons = _flat_kb(env)
        for label in ("✏️ Имя", "💼 Должность", "📝 О себе", "📄 CV",
                      "🔗 Ссылки", "📸 Фото/видео", "🌍 Страна", "✉️ Контакт",
                      "🗑 Удалить профиль"):
            assert label in buttons, label

    async def test_profile_view_button_same(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, callback_query=cbq("profile:view", 42)))
        assert any("Ваш профиль" in t for t in tgmock.sent_texts(env.main_bot))

    async def test_profile_without_profiles_shows_role_choice(self, env):
        # пользователь 42 верифицирован, но профилей нет
        await feed(env, upd(1, message=msg("/profile", 42)))
        assert any("Кто вы?" in t for t in tgmock.sent_texts(env.main_bot))


class TestCandidateFieldEdit:
    async def _made(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))

    async def test_edit_name(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:name", 42)))
        assert await get_state(env, 42) == "CandEdit:value"
        await feed(env, upd(20, message=msg("Анна Новая", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).display_name == "Анна Новая"
        assert any("Обновлённая карточка" in t
                   for t in tgmock.sent_texts(env.main_bot))
        assert await get_state(env, 42) is None

    async def test_edit_title(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:title", 42)))
        await feed(env, upd(20, message=msg("Senior Data Engineer", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).title == "Senior Data Engineer"

    async def test_edit_about_too_short_rejected(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:about", 42)))
        await feed(env, upd(20, message=msg("коротко", 42)))
        assert await get_state(env, 42) == "CandEdit:value"  # остались на шаге
        await feed(env, upd(21, message=msg(ABOUT2, 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).about == ABOUT2

    async def test_edit_country(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:country", 42)))
        await feed(env, upd(20, message=msg("Сербия", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).country == "Сербия"

    async def test_edit_links_and_skip_clears(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:links", 42)))
        await feed(env, upd(20, message=msg("https://linkedin.com/in/anna", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).links
        await feed(env, upd(21, callback_query=cbq("pe:c:links", 42)))
        await feed(env, upd(22, message=msg("/skip", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).links == ""

    async def test_edit_cv_bad_format(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:cv", 42)))
        await feed(env, upd(20, message=tgmock.msg(".", 42)))  # не документ
        assert any(texts.CAND_CV_BAD_FORMAT in t
                   or "не похоже на файл" in t
                   for t in tgmock.sent_texts(env.main_bot))
        await feed(env, upd(21, message=msg("зачем-то текст", 42)))
        assert any(texts.CAND_CV_INVALID in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_edit_cv_document(self, env):
        # v1.7 T7: байты CV обязаны совпадать с сигнатурой формата —
        # дефолтный фейк мока больше не проходит, даём настоящий PDF
        tgmock.download_stream(env.main_bot, b"%PDF-1.4 fake-edit\n")
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:cv", 42)))
        await feed(env, upd(20, message=doc_msg(42, name="new_cv.pdf")))
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_file_id == "doc-file"
            assert cand.cv_blob == b"%PDF-1.4 fake-edit\n"

    async def test_edit_media_photo(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:media", 42)))
        await feed(env, upd(20, message=photo_msg(42)))
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "photo_blob")
            assert cand.photo_file_id == "ph-file"
            assert cand.photo_blob == b"fake-file-bytes"

    async def test_edit_contact_manual(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:contact", 42)))
        # кнопка «Взять из Telegram» присутствует (B1.5)
        assert any("Взять из Telegram" in b for b in _flat_kb(env))
        await feed(env, upd(20, message=msg("https://t.me/anna_hr", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).contact == "@anna_hr"

    async def test_edit_contact_garbage_rejected(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:contact", 42)))
        await feed(env, upd(20, message=msg("напишите мне в личку", 42)))
        assert any(texts.CONTACT_INVALID in t
                   for t in tgmock.sent_texts(env.main_bot))
        assert await get_state(env, 42) == "CandEdit:value"

    async def test_contact_take_from_telegram(self, env):
        await self._made(env)
        await feed(env, upd(19, callback_query=cbq("pe:c:contact", 42)))
        await feed(env, upd(20, callback_query=cbq("pe:c:contact_tg", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).contact == "@u42"

    async def test_contact_take_from_telegram_no_username(self, env):
        from app.handlers.common import CandEdit

        await self._made(env)
        await set_state(env, 42, CandEdit.value, {"edit_field": "contact"})
        # pydantic-модель заморожена — подменяем from_user через model_copy
        cb = cbq("pe:c:contact_tg", 42).model_copy(
            update={"from_user": tgmock.tg_user(42, username=None)})
        await feed(env, upd(21, callback_query=cb))
        assert any("нет @username" in t for t in tgmock.sent_texts(env.main_bot))


class TestRecruiterFieldEdit:
    async def _made(self, env):
        async with env.sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_recruiter(s, 42, display_name="Anna",
                                     company="Acme", contact="@anna_hr")
            await s.commit()

    async def test_edit_company(self, env):
        await self._made(env)
        await feed(env, upd(1, callback_query=cbq("pe:r:company", 42)))
        assert await get_state(env, 42) == "RecEdit:value"
        await feed(env, upd(2, message=msg("Beta LLC", 42)))
        async with env.sessions() as s:
            assert (await repo.get_recruiter(s, 42)).company == "Beta LLC"

    async def test_edit_contact_link_normalized(self, env):
        await self._made(env)
        await feed(env, upd(1, callback_query=cbq("pe:r:contact", 42)))
        await feed(env, upd(2, message=msg("https://t.me/new_hr", 42)))
        async with env.sessions() as s:
            assert (await repo.get_recruiter(s, 42)).contact == "@new_hr"


class TestProfileDeletion:
    async def test_delete_candidate_full_cleanup(self, env, sessions):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        # рекрутер лайкнул анкету и оставил репорт
        async with sessions() as s:
            await repo.upsert_user(s, 100, "r100")
            await repo.set_recruiter(s, 100, display_name="R")
            await repo.toggle_resume_like(s, 100, 42)
            await repo.add_resume_report(s, 100, 42, "спам")
            await s.commit()
        await feed(env, upd(19, callback_query=cbq("pe:c:delete", 42)))
        assert any("уверены" in t.lower() for t in tgmock.sent_texts(env.main_bot))
        await feed(env, upd(20, callback_query=cbq("pe:c:delete_ok", 42)))
        async with sessions() as s:
            from app.models import ResumeLike, ResumeReport, User
            assert await repo.get_candidate(s, 42) is None
            assert (await s.scalars(
                __import__("sqlalchemy").select(ResumeLike))).all() == []
            rep = (await s.scalars(
                __import__("sqlalchemy").select(ResumeReport))).all()
            # v1.9 T3: репорт удаляется вместе с анкетой (было: resolved=True)
            assert rep == []
            assert await s.get(User, 42) is not None  # сам пользователь жив

    async def test_delete_recruiter_keeps_vacancies(self, env, sessions):
        from tests.test_repo import make_pv
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.upsert_user(s, 55, "u55")  # T6: FK на PG — лайкнутый кандидат
            await repo.set_recruiter(s, 42, display_name="R")
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="rec:v/1", title="Dev Vacancy"))
            v.author_user_id = 42
            await repo.toggle_resume_like(s, 42, 55)  # рекрутер лайкнул кого-то
            await s.commit()
            vid = v.id
        await feed(env, upd(1, callback_query=cbq("pe:r:delete", 42)))
        await feed(env, upd(2, callback_query=cbq("pe:r:delete_ok", 42)))
        async with sessions() as s:
            assert await repo.get_recruiter(s, 42) is None
            assert await repo.get_vacancy(s, vid) is not None  # вакансии живы
            from app.models import ResumeLike
            assert (await s.scalars(
                __import__("sqlalchemy").select(ResumeLike))).all() == []

    async def test_delete_cancelled(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, callback_query=cbq("pe:c:delete", 42)))
        await feed(env, upd(20, callback_query=cbq("pe:cancel", 42)))
        async with env.sessions() as s:
            assert await repo.get_candidate(s, 42) is not None  # не удалён


# ---------------------------------------------------------------- B2: онбординг

class TestOnboarding:
    async def test_step_numbering_10(self, env):
        """Все кандидатские тексты несут N/10, включая шаги 9 и 10."""
        sent: list[str] = []

        def grab(u):
            sent.extend(t for t in tgmock.sent_texts(env.main_bot)
                        if "Шаг" in t)

        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(19, callback_query=cbq("cand_consent:yes", 42)))  # T5
        grab(1)
        await feed(env, upd(2, message=msg("Анна", 42)))
        await feed(env, upd(3, message=msg("Python Dev", 42)))
        await feed(env, upd(4, message=msg(ABOUT, 42)))
        await feed(env, upd(10, message=doc_msg(42)))
        await feed(env, upd(11, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(12, callback_query=cbq("skip:cand_photo", 42)))
        await feed(env, upd(13, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(14, callback_query=cbq("crdone", 42)))
        await feed(env, upd(15, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(16, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(17, message=msg("Россия", 42)))
        all_texts = "\n".join(tgmock.sent_texts(env.main_bot))
        for i in range(1, 9):
            assert f"Шаг {i}/10" in all_texts, i
        assert "Шаг 9/10" in all_texts   # страна — «Почти готово»
        assert "Шаг 10/10" in all_texts  # периодичность — «Последний шаг»

    async def test_cv_step_has_skip_button(self, env):
        """B2.2: на шаге CV есть inline-кнопка «Пропустить»."""
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(19, callback_query=cbq("cand_consent:yes", 42)))  # T5
        await feed(env, upd(2, message=msg("Анна", 42)))
        await feed(env, upd(3, message=msg("Python Dev", 42)))
        await feed(env, upd(4, message=msg(ABOUT, 42)))
        datas = [d for kb in tgmock.sent_markups(env.main_bot)
                 for d in [b.callback_data for row in kb.inline_keyboard for b in row]]
        assert "skip:cand_cv" in datas

    async def test_cv_optional_skip_button(self, env):
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(19, callback_query=cbq("cand_consent:yes", 42)))  # T5
        await feed(env, upd(2, message=msg("Анна", 42)))
        await feed(env, upd(3, message=msg("Python Dev", 42)))
        await feed(env, upd(4, message=msg(ABOUT, 42)))
        # CV пропускаем кнопкой — профиль всё равно создаётся
        await feed(env, upd(10, callback_query=cbq("skip:cand_cv", 42)))
        assert await get_state(env, 42) == CandW.links.state
        await feed(env, upd(11, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(12, callback_query=cbq("skip:cand_photo", 42)))
        await feed(env, upd(13, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(14, callback_query=cbq("crdone", 42)))
        await feed(env, upd(15, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(16, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(17, message=msg("Россия", 42)))
        await feed(env, upd(18, callback_query=cbq("fq:daily", 42)))
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_file_id == "" and cand.cv_blob is None

    async def test_cv_bad_extension_rejected(self, env):
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(19, callback_query=cbq("cand_consent:yes", 42)))  # T5
        await feed(env, upd(2, message=msg("Анна", 42)))
        await feed(env, upd(3, message=msg("Python Dev", 42)))
        await feed(env, upd(4, message=msg(ABOUT, 42)))
        await feed(env, upd(10, message=doc_msg(42, name="virus.exe")))
        assert any(texts.CAND_CV_BAD_FORMAT in t
                   for t in tgmock.sent_texts(env.main_bot))
        assert await get_state(env, 42) == CandW.cv.state  # остались на шаге
        await feed(env, upd(11, message=doc_msg(42, name="cv.pdf")))
        assert await get_state(env, 42) == CandW.links.state

    async def test_first_match_after_wizard(self, env, sessions):
        """После завершения визарда — сразу первая подборка (B2.4)."""
        from datetime import timedelta

        from app.models import utcnow

        from tests.test_repo import make_pv
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:first/1",
                           title="First Python Job"))
            await repo.decide_vacancy(s, v.id, True, 1)
            # v1.7 T5: лента листается по срезу approved_at <= anchor
            # (целые секунды) — сдвигаем одобрение на пару секунд назад,
            # как «давно одобренную» в реальной выдаче
            v.approved_at = utcnow() - timedelta(seconds=2)
            await s.commit()
            vid = v.id
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        # карточка одобренной вакансии пришла сразу
        cards = [t for t in tgmock.sent_texts(env.main_bot)
                 if "First Python Job" in t]
        assert cards
        async with sessions() as s:
            assert len(await repo.sent_ids(s, 42, [vid])) == 1

    async def test_first_match_empty_promises(self, env):
        await run_candidate_wizard(env)
        n_before = len(tgmock.sent_texts(env.main_bot))
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        after = tgmock.sent_texts(env.main_bot)[n_before:]
        assert any(texts.FIRST_MATCH_EMPTY.strip() in t for t in after)


# ---------------------------------------------------------------- B4

class TestNoContactWarning:
    async def test_profile_warns_without_contact(self, env, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 42, username=None)
            await repo.set_candidate(s, 42, display_name="Аноним",
                                     title="Dev", about="x" * 100,
                                     roles=["python"], contact="")
            await s.commit()
        await feed(env, upd(1, message=msg("/profile", 42)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any("Контакт не указан" in t for t in sent)
        assert any("Указать контакт" in b for b in _flat_kb(env))
