"""Блок A (v1.4): мелкие исправления.

A1 — минимум «О себе» при редактировании профиля берётся из конфига
(CAND_ABOUT_MIN), хардкод-константа удалена; A2 — decide_vacancy атомарным
условным UPDATE (гонка двух админов не перезаписывает статус); A3 —
TTL-уборка создаёт надгробия батчами, без N+1; A4 — бэкфилл dedup-ключей
не трогает channel-контакты.
"""
from datetime import timedelta

from sqlalchemy import func, select

from app import repo
from app.db import backfill_dedup_keys
from app.models import SeenExternalId, Vacancy, utcnow
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd
from tests.test_block_a import run_candidate_wizard
from tests.test_repo import make_pv

ABOUT_OK_25 = "Python, SQL, ETL и дашборды"          # ровно 25 символов
ABOUT_SHORT_10 = "Всего лишь 1"                      # 10 символов


# ---------------------------------------------------------------- A1: минимум из конфига

class TestAboutMinFromConfig:
    async def test_edit_about_uses_cand_about_min(self, env, cfg):
        # минимум 20: 25 символов проходят, 10 — нет, в отказе «из 20»
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "cand_about_min": 20})
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))

        await feed(env, upd(19, callback_query=cbq("pe:c:about", 42)))
        assert await get_state(env, 42) == "CandEdit:value"
        await feed(env, upd(20, message=msg(ABOUT_SHORT_10, 42)))
        assert await get_state(env, 42) == "CandEdit:value"  # остались на шаге
        assert any("из 20" in t for t in tgmock.sent_texts(env.main_bot))

        await feed(env, upd(21, message=msg(ABOUT_OK_25, 42)))
        async with env.sessions() as s:
            assert (await repo.get_candidate(s, 42)).about == ABOUT_OK_25
        assert any("Обновлённая карточка" in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_wizard_and_edit_share_the_same_limit(self, env, cfg):
        """Минимум один и тот же в визарде и редактировании — константы
        больше нет, только cfg.cand_about_min."""
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "cand_about_min": 20})
        # v2.2 T5: «о себе» спрашивает дополнение анкеты
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        await feed(env, upd(2, callback_query=cbq("cand_consent:yes", 42)))
        await feed(env, upd(3, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(4, callback_query=cbq("crdone", 42)))
        await feed(env, upd(5, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(6, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(7, callback_query=cbq("fq:daily", 42)))
        await feed(env, upd(8, callback_query=cbq("cand_extra:start", 42)))
        await feed(env, upd(9, callback_query=cbq("skip:cand_title", 42)))
        await feed(env, upd(10, message=msg(ABOUT_SHORT_10, 42)))
        assert any("из 20" in t for t in tgmock.sent_texts(env.main_bot))
        env.main_bot.session.calls.clear()  # дальше смотрим только новые ответы
        await feed(env, upd(6, message=msg(ABOUT_OK_25, 42)))
        assert not any("из 20" in t for t in tgmock.sent_texts(env.main_bot))


# ---------------------------------------------------------------- A2: атомарное решение

class TestAtomicDecide:
    async def test_second_decide_returns_none_and_keeps_status(self, session):
        v = await repo.insert_parsed_vacancy(session, make_pv())
        first = await repo.decide_vacancy(session, v.id, True, 8111750343)
        assert first is not None and first.status == "approved"
        # второй админ нажал «Отклонить» на уже решённой — Null, статус цел
        second = await repo.decide_vacancy(session, v.id, False, 999, note="спам")
        assert second is None
        fresh = await repo.get_vacancy(session, v.id)
        assert fresh.status == "approved"
        assert fresh.approved_at is not None
        assert fresh.decided_by == 8111750343
        assert fresh.rejection_note == ""

    async def test_decide_missing_or_non_pending_returns_none(self, session):
        assert await repo.decide_vacancy(session, 123456, True, 1) is None
        v = await repo.insert_parsed_vacancy(session, make_pv())
        await repo.decide_vacancy(session, v.id, False, 1, note="нет контакта")
        assert await repo.decide_vacancy(session, v.id, True, 2) is None
        fresh = await repo.get_vacancy(session, v.id)
        assert (fresh.status, fresh.rejection_note) == ("rejected", "нет контакта")


# ---------------------------------------------------------------- A3: TTL-уборка без N+1

class TestTtlBatchTombstones:
    async def test_2500_expired_get_tombstones_and_rerun_ok(self, sessions, session):
        # 2500 просроченных вакансий — больше двух кусков _IN_CHUNK=1000
        old = utcnow() - timedelta(days=30)
        async with sessions() as s:
            for start in range(0, 2500, 500):
                s.add_all(Vacancy(
                    source="channel:x", external_id=f"tg:big/{i}",
                    title=f"Dev {i}", posted_at=old,
                    contact_kind="username", contact_value=f"@hr_{i}",
                ) for i in range(start, start + 500))
                await s.flush()
            await s.commit()
        async with sessions() as s:
            removed = await repo.delete_expired_vacancies(s, ttl_days=21)
            await s.commit()
            assert removed == 2500
            assert await s.scalar(
                select(func.count()).select_from(SeenExternalId)) == 2500
        # повторный вызов не падает (надгробия уже есть, вакансий нет)
        async with sessions() as s:
            assert await repo.delete_expired_vacancies(s, ttl_days=21) == 0
            await s.commit()
            assert await s.scalar(
                select(func.count()).select_from(SeenExternalId)) == 2500


# ---------------------------------------------------------------- A4: бэкфилл не трогает channel

class TestBackfillSkipsChannelContacts:
    async def test_channel_contact_not_rescanned_every_start(self, sessions, engine):
        async with sessions() as s:
            s.add(Vacancy(source="channel:jobs", external_id="tg:jobs/1",
                          title="Affiliate Manager", contact_kind="channel",
                          contact_value="x", dedup_key=""))
            s.add(Vacancy(source="channel:jobs", external_id="tg:jobs/2",
                          title="Retention Manager", contact_kind="username",
                          contact_value="hr_anna", dedup_key=""))
            await s.commit()
        # channel-контакт не попадает в выборку — обновлений нет
        assert await backfill_dedup_keys(engine) == 1
        async with sessions() as s:
            channel_v = await s.get(Vacancy, (await s.scalar(
                select(Vacancy.id).where(Vacancy.external_id == "tg:jobs/1"))))
            assert channel_v.dedup_key == ""      # не тронут
            user_v = await s.get(Vacancy, (await s.scalar(
                select(Vacancy.id).where(Vacancy.external_id == "tg:jobs/2"))))
            assert user_v.dedup_key != ""          # ключ пересчитан
            assert user_v.fingerprint != ""
        # второй старт — уже нечего обновлять
        assert await backfill_dedup_keys(engine) == 0
