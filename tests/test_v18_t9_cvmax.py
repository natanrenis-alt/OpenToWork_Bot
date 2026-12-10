"""v1.8 T9: лимит размера CV настраивается (CV_MAX_MB) и по умолчанию меньше.

Раньше потолок 15 МБ был захардкожен (CV_MAX_BYTES): CV хранится BLOB'ом
в PostgreSQL и раздувал хранилище и бэкапы Railway. Теперь лимит —
cfg.cv_max_mb (дефолт 5), проверяется в трёх местах: file_size на шаге
визарда, фактические байты после скачивания (save_candidate_from_state)
и редактирование профиля (cand_edit_cv). Тексты ошибок содержат
актуальное число мегабайт.
"""
from dataclasses import replace

from app import repo, texts
from app.distribution import ensure_blobs
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, doc_msg, msg, upd
from tests.test_block_a import ABOUT, run_candidate_wizard

MB = 1024 * 1024
SIX_MB = 6 * MB
# валидный PDF весом 6 МБ — проходит сигнатуру, но не дефолтный лимит
BIG_PDF = b"%PDF-1.4\n" + b"x" * SIX_MB


async def _to_cv_step(env, uid=42):
    """Визард до шага CV включительно (состояние CandW.cv)."""
    await feed(env, upd(1, callback_query=cbq("role:cand", uid)))
    await feed(env, upd(2, callback_query=cbq("cand_consent:yes", uid)))
    await feed(env, upd(3, message=msg("Анна", uid, 3)))
    await feed(env, upd(4, message=msg("Python Developer", uid, 4)))
    await feed(env, upd(5, message=msg(ABOUT, uid, 5)))


def _texts(env) -> list[str]:
    return tgmock.sent_texts(env.main_bot)


class TestConfigDefault:
    def test_default_is_5(self, cfg):
        assert cfg.cv_max_mb == 5

    def test_env_override(self, monkeypatch):
        from app.config import load_config

        monkeypatch.setenv("CV_MAX_MB", "9")
        # BOT_TOKEN/ADMIN_* обязательны — минимальный набор
        monkeypatch.setenv("BOT_TOKEN", "1:t")
        monkeypatch.setenv("ADMIN_BOT_TOKEN", "2:t")
        monkeypatch.setenv("ADMIN_IDS", "1")
        cfg = load_config()
        assert cfg.cv_max_mb == 9


class TestWizardFileSize:
    async def test_6mb_rejected_at_default_5(self, env):
        await _to_cv_step(env)
        await feed(env, upd(6, message=doc_msg(42, 6, size=SIX_MB)))
        assert any(texts.CAND_CV_TOO_BIG.format(mb=5) in t
                   for t in _texts(env))
        # шаг не пройден — приглашение к ссылкам не пришло
        assert not any("Шаг 5" in t for t in _texts(env))
        from app.handlers.candidate import CandW

        assert await get_state(env, 42) == CandW.cv.state

    async def test_6mb_accepted_when_limit_10(self, env):
        env.ctx.cfg = replace(env.ctx.cfg, cv_max_mb=10)
        await _to_cv_step(env)
        await feed(env, upd(6, message=doc_msg(42, 6, size=SIX_MB)))
        assert not any("Файл больше" in t for t in _texts(env))
        assert any("Шаг 5" in t for t in _texts(env))   # шаг пройден

    async def test_error_text_has_actual_number(self, env):
        env.ctx.cfg = replace(env.ctx.cfg, cv_max_mb=10)
        await _to_cv_step(env)
        # 11 МБ при лимите 10 — в тексте именно 10
        await feed(env, upd(6, message=doc_msg(42, 6, size=11 * MB)))
        assert any("Файл больше 10 МБ" in t for t in _texts(env))


class TestWizardBytesRecheck:
    async def test_oversize_bytes_rejected(self, env, sessions):
        """file_size маленький (проходит шаг), но скачанные байты — 6 МБ:
        повторная проверка не пускает блоб в БД, CV сбрасывается целиком."""
        await _to_cv_step(env)
        tgmock.download_stream(env.main_bot, BIG_PDF)
        await feed(env, upd(6, message=doc_msg(42, 6, size=1000)))
        await feed(env, upd(10, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(11, callback_query=cbq("skip:cand_photo", 42)))
        await feed(env, upd(12, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(13, callback_query=cbq("crdone", 42)))
        await feed(env, upd(14, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(15, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(16, message=msg("Россия", 42, 16)))
        await feed(env, upd(17, callback_query=cbq("fq:instant", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None            # профиль жив
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob is None        # блоб в БД не поехал
            assert cand.cv_file_id == ""       # CV сброшен целиком
        assert any(texts.CAND_CV_TOO_BIG.format(mb=5) in t
                   for t in _texts(env))

    async def test_oversize_bytes_saved_when_limit_10(self, env, sessions):
        """При CV_MAX_MB=10 тот же 6-МБ PDF сохраняется."""
        env.ctx.cfg = replace(env.ctx.cfg, cv_max_mb=10)
        await _to_cv_step(env)
        tgmock.download_stream(env.main_bot, BIG_PDF)
        await feed(env, upd(6, message=doc_msg(42, 6, size=1000)))
        await feed(env, upd(10, callback_query=cbq("skip:cand_links", 42)))
        await feed(env, upd(11, callback_query=cbq("skip:cand_photo", 42)))
        await feed(env, upd(12, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(13, callback_query=cbq("crdone", 42)))
        await feed(env, upd(14, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(15, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(16, message=msg("Россия", 42, 16)))
        await feed(env, upd(17, callback_query=cbq("fq:instant", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob == BIG_PDF
            assert cand.cv_file_id == "doc-file"


class TestEditCv:
    async def _made(self, env):
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        await feed(env, upd(19, callback_query=cbq("profile:view", 42)))
        await feed(env, upd(20, callback_query=cbq("pe:c:cv", 42)))

    async def test_edit_6mb_rejected_state_kept(self, env, sessions):
        await self._made(env)
        await feed(env, upd(21, message=doc_msg(42, 21, size=SIX_MB)))
        assert any(texts.CAND_CV_TOO_BIG.format(mb=5) in t
                   for t in _texts(env))
        from app.handlers.common import CandEdit

        assert await get_state(env, 42) == CandEdit.value.state
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob is None

    async def test_edit_oversize_bytes_rejected(self, env, sessions):
        """file_size прошёл, байты — нет: сохранения нет, состояние живо."""
        await self._made(env)
        tgmock.download_stream(env.main_bot, BIG_PDF)
        await feed(env, upd(21, message=doc_msg(42, 21, size=1000)))
        assert any(texts.CAND_CV_TOO_BIG.format(mb=5) in t
                   for t in _texts(env))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob is None
            assert cand.cv_file_id == ""

    async def test_edit_6mb_saved_when_limit_10(self, env, sessions):
        env.ctx.cfg = replace(env.ctx.cfg, cv_max_mb=10)
        await self._made(env)
        tgmock.download_stream(env.main_bot, BIG_PDF)
        await feed(env, upd(21, message=doc_msg(42, 21, size=SIX_MB)))
        assert not any("Файл больше" in t for t in _texts(env))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob == BIG_PDF
            assert cand.cv_file_id == "doc-file"


class TestRejectedTextTemplate:
    def test_rejected_text_uses_mb_placeholder(self):
        # сигнатурный текст тоже с актуальным числом, не «15 МБ»
        assert "{mb}" in texts.CAND_CV_REJECTED
        assert "15" not in texts.CAND_CV_REJECTED
