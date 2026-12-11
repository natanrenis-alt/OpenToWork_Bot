"""БЛОК A (новое ТЗ): критичные баги и дыры — A1, A4–A9.

A1 — кросс-источниковая дедупликация (fingerprint + dedup_key + TTL-окно);
A4 — дыра верификации в CallbackQuery; A5 — раздельная деактивация профилей;
A6 — прерванные рассылки; A7 — планировщик по Москве; A8 — чистка FSM и
индексы; A9 — обязательный ADMIN_IDS.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import text

from app import repo, texts
from app.config import Config
from app.db import init_db
from app.handlers.common import Verify
from app.models import FsmRecord, Vacancy, utcnow
from app.parsing import content_fingerprint, normalize_for_dedup
from app.textparse import parse_vacancy_text
from tests import tgmock
from tests.conftest import feed, get_state, set_state
from tests.tgmock import cbq, msg, upd

ADMIN = 8111750343


# ---------------------------------------------------------------- A1

class TestNormalizeForDedup:
    def test_strips_links_mentions_emoji_and_case(self):
        a = normalize_for_dedup(
            "🔥 Senior PYTHON Разработчик ёлка @hr_one "
            "https://t.me/hr_one — Удалённо!")
        b = normalize_for_dedup("senior python разработчик елка\nудаленно")
        assert a == b
        assert "@" not in a and "http" not in a and "🔥" not in a

    def test_fingerprint_ignores_formatting(self):
        assert content_fingerprint(
            "Senior  PYTHON  Разработчик", "Acme  Corp.",
            "Опыт от 3 лет.\nУдалённо!") == content_fingerprint(
            "senior python разработчик", "acme corp.",
            "опыт от 3 лет. удалённо")


class TestCrossSourceDedup:
    async def test_same_text_two_channels_one_row(self, session):
        """Один текст из channel:a и channel:b (разное форматирование, разные
        post id и external_id) — в базе остаётся одна вакансия."""
        pv_a = parse_vacancy_text(
            "🔥 SENIOR PYTHON DEVELOPER 🔥\n\nУдалённо, 3000-5000$.\n"
            "Опыт от 3 лет.\nОтклик: @hr_one",
            source="channel:a", external_id="tg:a/100")
        pv_b = parse_vacancy_text(
            "Senior Python Developer\nУдалённо, 3000-5000$.\nОпыт от 3 лет.\n"
            "Отклик: @hr_one",
            source="channel:b", external_id="tg:b/200")
        v1 = await repo.insert_parsed_vacancy(session, pv_a)
        assert v1 is not None
        assert await repo.insert_parsed_vacancy(session, pv_b) is None

    async def test_repost_new_post_id_same_channel_deduped(self, session):
        pv1 = parse_vacancy_text(
            "Middle QA Engineer\nУдалённо.\nТестирование.\nОтклик: @qa_hr",
            source="channel:a", external_id="tg:a/1")
        pv2 = parse_vacancy_text(
            "Middle QA Engineer\nУдалённо.\nТестирование.\nОтклик: @qa_hr",
            source="channel:a", external_id="tg:a/999")
        assert await repo.insert_parsed_vacancy(session, pv1) is not None
        assert await repo.insert_parsed_vacancy(session, pv2) is None

    async def test_rejected_vacancy_not_returned(self, session):
        """Отклонённая админом вакансия не возвращается в модерацию."""
        v = await repo.insert_parsed_vacancy(session, parse_vacancy_text(
            "Go Developer\nУдалённо.\nБэкенд на Go.\nОтклик: @go_hr",
            source="channel:a", external_id="tg:a/5"))
        await repo.decide_vacancy(session, v.id, False, 1)
        dup = await repo.insert_parsed_vacancy(session, parse_vacancy_text(
            "Go Developer\nУдалённо.\nБэкенд на Go.\nОтклик: @go_hr",
            source="channel:b", external_id="tg:b/7"))
        assert dup is None

    async def test_same_title_different_contacts_not_merged(self, session):
        """Одинаковые названия, но разные рекрутеры и описания — не дубликат."""
        v1 = await repo.insert_parsed_vacancy(session, parse_vacancy_text(
            "Middle QA Engineer\nУдалённо.\nТестирование платежей.\nОтклик: @hr_a",
            source="channel:q", external_id="tg:q/1"))
        v2 = await repo.insert_parsed_vacancy(session, parse_vacancy_text(
            "Middle QA Engineer\nУдалённо.\nТестирование гейминга.\nОтклик: @hr_b",
            source="channel:q", external_id="tg:q/2"))
        assert v1 is not None and v2 is not None
        assert v1.dedup_key != v2.dedup_key

    async def test_dup_beyond_ttl_window_allowed(self, session):
        """Совпавший дубль старше TTL не блокирует вставку: ему и так скоро
        уборка (иначе отклонённая год назад вакансия жила бы вечно)."""
        old = await repo.insert_parsed_vacancy(session, parse_vacancy_text(
            "Rust Developer\nУдалённо.\nБлокчейн на Rust.\nОтклик: @rust_hr",
            source="channel:a", external_id="tg:a/old",
            posted_at_iso=(utcnow() - timedelta(days=40)).isoformat()))
        assert old is not None
        fresh = await repo.insert_parsed_vacancy(session, parse_vacancy_text(
            "Rust Developer\nУдалённо.\nБлокчейн на Rust.\nОтклик: @rust_hr",
            source="channel:b", external_id="tg:b/new"))
        assert fresh is not None

    async def test_ttl_days_param_narrows_window(self, session):
        """ttl_days управляет окном: при ttl_days=60 сорокадневный дубль
        уже блокирует вставку."""
        await repo.insert_parsed_vacancy(session, parse_vacancy_text(
            "Scala Developer\nУдалённо.\nДата-инженерия.\nОтклик: @scala_hr",
            source="channel:a", external_id="tg:a/40d",
            posted_at_iso=(utcnow() - timedelta(days=40)).isoformat()))
        dup = await repo.insert_parsed_vacancy(
            session, parse_vacancy_text(
                "Scala Developer\nУдалённо.\nДата-инженерия.\nОтклик: @scala_hr",
                source="channel:b", external_id="tg:b/x"),
            ttl_days=60)
        assert dup is None


class TestDedupBackfillAndMigration:
    """init_db на базе со схемой v1 (без dedup_key) мигрирует и бэкфиллит."""

    async def test_v1_schema_migrated_and_backfilled(self, tmp_path):
        from sqlalchemy.ext.asyncio import create_async_engine
        from sqlalchemy.ext.asyncio import AsyncSession

        url = f"sqlite+aiosqlite:///{tmp_path}/v1.db"
        engine = create_async_engine(url)
        from app.models import Base
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # имитируем схему v1: колонки дедупа ещё не существовали
            await conn.execute(text("DROP INDEX IF EXISTS ix_vacancies_dedup_key"))
            await conn.execute(text("ALTER TABLE vacancies DROP COLUMN dedup_key"))
            await conn.execute(text(
                "INSERT INTO vacancies (source, external_id, title, company, "
                "salary, work_format, employment, grade, location, "
                "description, skills, contact_kind, contact_value, "
                "contact_display, contact_url, extra_contacts, url, "
                "fingerprint, roles, status, posted_at, created_at, "
                "rejection_note) VALUES "
                "('channel:x', 'tg:x/1', 'Python Developer', 'Acme', "
                "'', '', '', '', '', 'Описание на русском', '[]', "
                "'username', 'hr_one', '@hr_one', 'https://t.me/hr_one', "
                "'[]', '', 'old-fp', '[]', 'approved', "
                "'2026-12-01 10:00:00', '2026-12-01 10:00:00', '')"))
        await init_db(engine)  # миграция + бэкфилл
        async with AsyncSession(engine) as s:
            v = await s.get(Vacancy, 1)
            assert v.dedup_key  # ключ пересчитан
            assert v.fingerprint != "old-fp"  # и отпечаток тоже
            assert v.fingerprint == content_fingerprint(
                v.title, v.company, v.description)
        await engine.dispose()


# ---------------------------------------------------------------- A4

class TestVerifyCallbackHole:
    async def test_unverified_cand_callback_opens_wizard(self, env):
        """v2.2 T6: VERIFY_SCOPE=recruiter — неверифицированный в
        waiting_answer жмёт role:cand и попадает в онбординг кандидата
        (пример математикой кандидатские действия не сторожит)."""
        from dataclasses import replace

        from app.handlers.candidate import CandW
        env.ctx.cfg = replace(env.ctx.cfg, verify_scope="recruiter")
        async with env.sessions() as s:
            await repo.upsert_user(s, 55, "u55")  # без verified_at
            await s.commit()
        await set_state(env, 55, Verify.waiting_answer,
                        {"vq": "2 + 2", "va": 4, "attempts": 3})
        await feed(env, upd(1, callback_query=cbq("role:cand", 55)))
        sent = tgmock.sent_texts(env.main_bot)
        assert texts.CONSENT_ASK in sent  # визард кандидата начался
        assert await get_state(env, 55) == CandW.consent.state

    async def test_unverified_callback_gets_task_not_wizard(self, env):
        """A4 в режиме VERIFY_SCOPE=all: неверифицированный в
        waiting_answer жмёт role:cand — получает новый пример, а не
        визард (прежнее поведение сохранено для all)."""
        from dataclasses import replace

        env.ctx.cfg = replace(env.ctx.cfg, verify_scope="all")
        async with env.sessions() as s:
            await repo.upsert_user(s, 55, "u55")  # без verified_at
            await s.commit()
        await set_state(env, 55, Verify.waiting_answer,
                        {"vq": "2 + 2", "va": 4, "attempts": 3})
        await feed(env, upd(1, callback_query=cbq("role:cand", 55)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any("Решите пример" in t for t in sent)
        assert not any("Шаг 1" in t for t in sent)  # визард не начался
        assert await get_state(env, 55) == Verify.waiting_answer.state

    async def test_verify_retry_callback_still_works(self, env):
        """verify:retry остаётся доступным неверифицированному (кулдаун)."""
        async with env.sessions() as s:
            u = await repo.upsert_user(s, 56, "u56")
            u.verify_locked_until = utcnow() + timedelta(minutes=9)
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("verify:retry", 56)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any("Подождите" in t for t in sent)


# ---------------------------------------------------------------- A5

class TestDeactivationSplit:
    async def _seed(self, sessions, cand: bool, rec: bool, uid: int = 42):
        async with sessions() as s:
            await repo.upsert_user(s, uid, "u")
            if cand:
                await repo.set_candidate(s, uid, display_name="C", title="T",
                                         about="x", roles=["python"],
                                         levels=["senior"])
            if rec:
                await repo.set_recruiter(s, uid, display_name="R")
            await s.commit()

    async def test_cand_only(self, env):
        await self._seed(env.sessions, cand=True, rec=False)
        await feed(env, upd(1, callback_query=cbq("deact:cand", 42)))
        async with env.sessions() as s:
            c = await repo.get_candidate(s, 42)
            r = await repo.get_recruiter(s, 42)
            assert c.active is False
            assert r is None
        # повторное включение
        await feed(env, upd(2, callback_query=cbq("deact:cand", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).active is True

    async def test_rec_only(self, env):
        await self._seed(env.sessions, cand=False, rec=True)
        await feed(env, upd(1, callback_query=cbq("deact:rec", 42)))
        async with env.sessions() as s:
            assert (await repo.get_recruiter(s, 42)).active is False
            assert await repo.get_candidate(s, 42) is None

    async def test_both_profiles_toggle_independently(self, env):
        await self._seed(env.sessions, cand=True, rec=True)
        await feed(env, upd(1, callback_query=cbq("deact:cand", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).active is False
            assert (await repo.get_recruiter(s, 42)).active is True  # не тронут

    async def test_rec_button_without_profile(self, env):
        await self._seed(env.sessions, cand=True, rec=False)
        await feed(env, upd(1, callback_query=cbq("deact:rec", 42)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any(texts.PROFILE_NO_REC in t for t in sent)

    async def test_legacy_toggle_alias_toggles_both(self, env):
        """Старый deact:toggle (сообщения в старых чатах) работает как раньше."""
        await self._seed(env.sessions, cand=True, rec=True)
        await feed(env, upd(1, callback_query=cbq("deact:toggle", 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).active is False
            assert (await repo.get_recruiter(s, 42)).active is False

    async def test_settings_kb_per_profile(self, env):
        """F1.2: экран настроек редактируется на месте (EditMessageText)."""
        from aiogram.methods import EditMessageText

        await self._seed(env.sessions, cand=False, rec=True)
        await feed(env, upd(1, callback_query=cbq("settings:open", 42)))
        kb_calls = [c.reply_markup for c in
                    tgmock.calls_of(env.main_bot, EditMessageText)
                    if c.reply_markup]
        assert kb_calls  # редактирование на месте, а не новое сообщение
        flat = [b.text for row in kb_calls[-1].inline_keyboard for b in row]
        assert any("профиль рекрутера" in t for t in flat)
        assert not any("Роли и уровень" in t for t in flat)  # кандидата нет


# ---------------------------------------------------------------- A6

class TestBroadcastInterrupt:
    async def test_interrupt_broadcasts_marks_running(self, sessions):
        async with sessions() as s:
            b1 = await repo.create_broadcast(s, 1, "текст", "all")
            await repo.update_broadcast(s, b1.id, sent=5, failed=0,
                                        status="done")
            b2 = await repo.create_broadcast(s, 1, "ещё", "cand")
            await s.commit()
            bid = b2.id
        async with sessions() as s:
            interrupted = await repo.interrupt_broadcasts(s)
            await s.commit()
        assert [b.id for b in interrupted] == [bid]  # done не трогаем
        async with sessions() as s:
            from app.models import Broadcast
            b = await s.get(Broadcast, bid)
            assert b.status == "interrupted"

    async def test_bc_go_keeps_task_reference(self, env, monkeypatch):
        """bc_go держит ссылку на фоновую задачу (A6.1): GC не убьёт рассылку."""
        import app.handlers.admin as admin_mod

        started, release = asyncio.Event(), asyncio.Event()

        async def fake_broadcast(ctx, bid, text, target):
            started.set()
            await release.wait()

        monkeypatch.setattr(admin_mod, "run_broadcast", fake_broadcast)
        await feed(env, upd(1, message=msg("/broadcast", ADMIN)))
        await feed(env, upd(2, message=msg("Всем привет", ADMIN)))
        await feed(env, upd(3, callback_query=cbq("bc:all", ADMIN)))
        await feed(env, upd(4, callback_query=cbq("bc:go", ADMIN)))
        await asyncio.wait_for(started.wait(), timeout=2)
        assert admin_mod._BG_TASKS  # ссылка живая
        release.set()
        for _ in range(50):
            if not admin_mod._BG_TASKS:
                break
            await asyncio.sleep(0.02)
        assert not admin_mod._BG_TASKS  # done_callback убрал задачу


# ---------------------------------------------------------------- A7

class TestMskScheduler:
    async def test_sunday_utc_is_monday_msk_weekly_runs(self, env, monkeypatch):
        """23:30 UTC воскресенья = понедельник 02:30 по Москве: еженедельный
        дайджест запускается в понедельник, а не неделю спустя (A7)."""
        from zoneinfo import ZoneInfo

        from app import runner

        sunday_utc = datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc)
        msk = sunday_utc.astimezone(ZoneInfo("Europe/Moscow"))
        assert msk.weekday() == 0 and msk.hour == 2  # понедельник в Москве
        monkeypatch.setattr(runner, "_msk_now", lambda: msk)

        calls: dict[str, object] = {}

        async def fake_digests(ctx, weekly=True):
            calls["weekly"] = weekly
            return {"daily": 0, "weekly": 0, "leftover": 0}

        monkeypatch.setattr(runner, "run_digests", fake_digests)
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "digest_hour_msk": 2})
        await runner.run_scheduler_tick(env.ctx)
        assert calls.get("weekly") is True
        # маркер — московская дата (понедельник), не UTC-воскресенье
        async with env.sessions() as s:
            assert await repo.kv_get(s, "digest_last_day") == "2026-12-07"

    async def test_no_digest_before_hour(self, env, monkeypatch):
        from zoneinfo import ZoneInfo

        from app import runner

        msk = datetime(2026, 12, 7, 1, 0, tzinfo=ZoneInfo("Europe/Moscow"))
        monkeypatch.setattr(runner, "_msk_now", lambda: msk)
        calls = []

        async def fake_digests(ctx, weekly=True):
            calls.append(weekly)
            return {}

        monkeypatch.setattr(runner, "run_digests", fake_digests)
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "digest_hour_msk": 2})
        await runner.run_scheduler_tick(env.ctx)
        assert calls == []  # 01:00 < 02:00 — рано


# ---------------------------------------------------------------- A8

class TestFsmCleanupAndIndexes:
    async def test_delete_stale_fsm(self, sessions):
        async with sessions() as s:
            s.add(FsmRecord(key="stale", state=None, data="{}",
                            updated_at=utcnow() - timedelta(days=8)))
            s.add(FsmRecord(key="fresh", state="CandW:name", data="{}",
                            updated_at=utcnow() - timedelta(days=1)))
            await s.commit()
        async with sessions() as s:
            removed = await repo.delete_stale_fsm(s, days=7)
            await s.commit()
            assert removed == 1
            assert await s.get(FsmRecord, "stale") is None
            assert await s.get(FsmRecord, "fresh") is not None

    async def test_new_indexes_exist(self, engine):
        """T6: диалект-независимая проверка через Inspector — sqlite_master
        только на SQLite, на PostgreSQL каталог другой."""
        async with engine.connect() as conn:
            names = await conn.run_sync(lambda c: {
                i["name"]
                for t in ("vacancy_likes", "resume_likes", "sent_vacancies",
                          "vacancy_reports", "vacancies")
                for i in sa_inspect(c).get_indexes(t)
            })
        assert {
            "ix_vacancy_likes_vacancy", "ix_resume_likes_candidate",
            "ix_sent_vacancies_vacancy", "ix_vacancy_reports_user_vac",
            "ix_vacancies_dedup_key",
        } <= names

    async def test_no_files_dir_in_config(self, cfg):
        """FILES_DIR удалён из конфигурации (A8.2)."""
        assert not hasattr(cfg, "files_dir")


# ---------------------------------------------------------------- A9

class TestAdminIdsRequired:
    def test_no_hardcoded_default(self, monkeypatch):
        monkeypatch.delenv("ADMIN_IDS", raising=False)
        cfg = Config(bot_token="1:t", admin_bot_token="2:t")
        assert cfg.admin_ids == ()
        assert cfg.admin_chat_id == 0

    async def test_main_exits_without_admin_ids(self, monkeypatch):
        from app import runner

        monkeypatch.setattr(
            "app.runner.load_config",
            lambda: Config(bot_token="1:t", admin_bot_token="2:t"))
        with pytest.raises(SystemExit, match="ADMIN_IDS"):
            await runner.main()

    def test_env_admin_ids_parsed(self, monkeypatch):
        monkeypatch.setenv("ADMIN_IDS", "111, 222")
        cfg = Config(bot_token="1:t", admin_bot_token="2:t")
        assert cfg.admin_ids == (111, 222)
        assert cfg.admin_chat_id == 111
