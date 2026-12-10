"""v1.7 T7: проверка содержимого CV — сигнатуры файлов (app/files.py).

Раньше CV проверялся только по расширению имени и заявленному file_size:
блоб в БД мог оказаться чем угодно (exe под именем cv.pdf). Теперь байты
сверяются с сигнатурой заявленного формата: подменённый файл не
записывается ни в визарде, ни при редактировании профиля; пользователю
уходит CAND_CV_REJECTED, FSM редактирования не сбрасывается.

v1.8 T9: CAND_CV_REJECTED — шаблон с {mb} (размер из конфига CV_MAX_MB,
дефолт 5), поэтому ассерты форматируют константу с mb=5.
"""
import pytest

from app import repo, texts
from app.distribution import ensure_blobs
from app.files import cv_bytes_match
from app.handlers.candidate import save_candidate_from_state
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, doc_msg, upd
from tests.test_block_a import ABOUT, run_candidate_wizard

# сигнатуры: (имя, валидные байты, подменённые байты — «exe»)
FORMATS = [
    ("cv.pdf", b"%PDF-1.7\n% OpenToWork\n(binary pdf body)", b"MZ\x90\x00exe"),
    ("cv.docx", b"PK\x03\x04\x14\x00\x06\x00", b"MZ\x90\x00exe"),
    ("cv.odt", b"PK\x03\x04 odt content", b"MZ\x90\x00exe"),
    ("cv.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"MZ\x90\x00exe"),
    ("cv.rtf", b"{\\rtf1\\ansi cv", b"MZ\x90\x00exe"),
    ("cv.txt", "Анна Ковалёва — Python Developer".encode(), b"MZ\x90\x00\x00"),
]
EXE_AS_PDF = b"MZ\x90\x00exe-payload"


class TestCvBytesMatch:
    @pytest.mark.parametrize("name,valid,fake", FORMATS)
    def test_valid_signature_accepted(self, name, valid, fake):
        assert cv_bytes_match(name, valid) is True

    @pytest.mark.parametrize("name,valid,fake", FORMATS)
    def test_forged_signature_rejected(self, name, valid, fake):
        # exe под именем резюме — содержимое не совпало с форматом
        assert cv_bytes_match(name, fake) is False

    def test_extension_case_insensitive(self):
        assert cv_bytes_match("CV.PDF", b"%PDF-1.4 x") is True
        assert cv_bytes_match("Resume.DOCX", b"PK\x03\x04x") is True

    def test_unknown_extension_rejected(self):
        assert cv_bytes_match("cv.exe", b"%PDF-1.4") is False
        assert cv_bytes_match("cv", b"%PDF-1.4") is False

    def test_empty_bytes_rejected(self):
        assert cv_bytes_match("cv.pdf", b"") is False

    def test_pdf_signature_deeper_in_header(self):
        # %PDF- может стоять не в самом начале (первые 1024 байта)
        assert cv_bytes_match("cv.pdf", b"\xef\xbb\xbf" + b" " * 10
                              + b"%PDF-1.4 body") is True
        # дальше килобайта — уже не считается
        assert cv_bytes_match("cv.pdf", b" " * 2000 + b"%PDF-1.4") is False

    def test_txt_binary_zero_rejected(self):
        assert cv_bytes_match("cv.txt", b"text\x00binary") is False
        assert cv_bytes_match("cv.txt", "чистый текст".encode()) is True

    def test_rtf_leading_whitespace_ok(self):
        assert cv_bytes_match("cv.rtf", b"  \n {\\rtf1}") is True


class TestWizardSave:
    async def test_forged_pdf_not_saved(self, env, sessions):
        """Wizard-сохранение с «фейковым» PDF: ни cv_blob, ни cv_file_id,
        пользователю уходит CAND_CV_REJECTED, профиль создаётся."""
        # дефолтный поток мока отдаёт байты без PDF-сигнатуры
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        assert any(texts.CAND_CV_REJECTED.format(mb=5) in t
                   for t in tgmock.sent_texts(env.main_bot))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None  # профиль сохранён, CV — нет
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob is None
            assert cand.cv_file_id == ""
            assert cand.cv_file_name == ""

    async def test_real_pdf_saved(self, env, sessions):
        """Настоящий PDF записывается: и блоб, и file_id."""
        tgmock.download_stream(env.main_bot, b"%PDF-1.7 real cv\n")
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        assert not any(texts.CAND_CV_REJECTED.format(mb=5) in t
                       for t in tgmock.sent_texts(env.main_bot))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob == b"%PDF-1.7 real cv\n"
            assert cand.cv_file_id == "doc-file"
            assert cand.cv_file_name == "cv.pdf"

    async def test_rejection_message_failure_swallowed(self, env, sessions,
                                                       monkeypatch):
        """Ошибка отправки CAND_CV_REJECTED не роняет сохранение профиля."""
        from aiogram.exceptions import TelegramAPIError
        from aiogram.methods import SendMessage

        def boom(bot, method):
            if texts.CAND_CV_REJECTED.format(mb=5) in (method.text or ""):
                raise TelegramAPIError(method=method, message="forbidden")
            return bot.session._default(bot, method)

        env.main_bot.session.results[SendMessage] = boom
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None  # профиль жив, CV отклонён молча

    async def test_failed_download_still_keeps_file_id(self, env, sessions,
                                                       monkeypatch):
        """Скачивание не удалось (None) — прежнее поведение: file_id
        сохраняется без блоба, пользователь ошибки не видит."""


        async def _none(bot, file_id):
            return None

        monkeypatch.setattr(
            "app.handlers.candidate._download", _none)
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            assert cand.cv_file_id == "doc-file"
            assert not any(texts.CAND_CV_REJECTED.format(mb=5) in t
                           for t in tgmock.sent_texts(env.main_bot))


class TestEditCvMagic:
    async def _made(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, callback_query=cbq("profile:view", 42)))

    async def test_forged_cv_rejected_state_kept(self, env, sessions):
        """Редактирование CV: подменённый файл не сохраняется, FSM не
        сбрасывается — можно прислать настоящий следующим сообщением."""
        await self._made(env)
        await feed(env, upd(20, callback_query=cbq("pe:c:cv", 42)))
        tgmock.download_stream(env.main_bot, EXE_AS_PDF)
        await feed(env, upd(21, message=doc_msg(42, name="virus.pdf")))
        assert any(texts.CAND_CV_REJECTED.format(mb=5) in t
                   for t in tgmock.sent_texts(env.main_bot))
        from app.handlers.common import CandEdit

        from tests.conftest import get_state
        assert await get_state(env, 42) == CandEdit.value.state
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob is None
            assert cand.cv_file_id == ""
        # настоящий PDF тем же шагом — сохраняется
        tgmock.download_stream(env.main_bot, b"%PDF-1.4 real\n")
        await feed(env, upd(22, message=doc_msg(42, name="real.pdf")))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob == b"%PDF-1.4 real\n"
            assert cand.cv_file_id == "doc-file"


class TestSaveHelper:
    async def test_direct_call_rejects_forged(self, env, sessions):
        """save_candidate_from_state напрямую: подмена не пишется,
        настоящий файл — пишется (юнит-путь без полного визарда; в проде
        сохранение всегда создаёт свежий профиль, поэтому настоящий файл
        проверяем на новом пользователе)."""
        from app.models import User

        data = {"cv_file_id": "doc-file", "cv_file_name": "cv.pdf",
                "name": "Анна", "title": "Python Dev", "about": ABOUT,
                "sel_roles": ["python"], "sel_levels": ["senior"]}
        # фейковые байты — пользователь 42
        async with sessions() as s:
            user42 = User(id=42, username="u42", first_name="Т")
            await save_candidate_from_state(
                env.ctx, s, user42, data, "instant")
            await s.commit()
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob is None and cand.cv_file_id == ""
        # настоящие байты — пользователь 43
        tgmock.download_stream(env.ctx.bot, b"%PDF-1.5 direct\n")
        async with sessions() as s:
            user43 = User(id=43, username="u43", first_name="Т")
            await repo.upsert_user(s, 43, "u43")
            await s.commit()
            await save_candidate_from_state(
                env.ctx, s, user43, data, "instant")
            await s.commit()
        async with sessions() as s:
            cand = await repo.get_candidate(s, 43)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob == b"%PDF-1.5 direct\n"
            assert cand.cv_file_id == "doc-file"
