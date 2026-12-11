"""Блок 1: критические баги — кулдаун верификации, гейт, профили, репорты,
надгробия TTL, изоляция стадий воркера, блоклист каналов, UTC-даты, DbStorage.

Каждый класс закрывает один пункт блока 1.
"""
import inspect
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, SendMessage
from sqlalchemy import func, select

from app import repo, texts
from app.distribution import ensure_blobs
from app.fsm_storage import DbStorage
from app.gate import Gate
from app.handlers.candidate import CandW
from app.handlers.recruiter import RecW
from app.models import SeenExternalId, utcnow
from app.runner import _detach_routers, build_admin_dispatcher
from app.textparse import parse_vacancy_text
from app.verification import COOLDOWN_SEC
from tests import tgmock
from tests.conftest import feed, get_state, set_state
from tests.tgmock import cbq, doc_msg, msg, upd
from tests.test_block_a import markup_datas, run_candidate_wizard, \
    run_cand_extra_full
from tests.test_repo import make_pv

ADMIN = 8111750343


def sent(bot) -> str:
    return "\n".join(tgmock.sent_texts(bot))


def cb_answers(bot) -> list[str]:
    return [c.text or "" for c in tgmock.calls_of(bot, AnswerCallbackQuery)]


async def wrong_answers(env, uid: int, n: int = 3) -> None:
    """N неверных ответов на пример верификации (любой нечисловой текст)."""
    for i in range(n):
        await feed(env, upd(100 + i, message=msg("абракадабра", uid)))


# ---------------------------------------------------------------- 1.1 кулдаун


class TestVerifyCooldown:
    async def test_three_wrong_answers_set_lock(self, env):
        # v2.2 T6: пример выдаётся на рекрутерское действие (/start больше
        # не спрашивает — дефолт VERIFY_SCOPE=recruiter)
        uid = 77
        await feed(env, upd(1, message=msg("/post", uid)))
        assert await get_state(env, uid) is not None  # пример выдан
        await wrong_answers(env, uid)
        assert texts.VERIFY_EXHAUSTED in sent(env.main_bot)
        assert await get_state(env, uid) is None
        async with env.sessions() as s:
            u = await repo.get_user(s, uid)
            left = repo.verify_lock_left(u)
            assert 0 < left <= COOLDOWN_SEC

    async def test_retry_refused_while_locked(self, env):
        uid = 77
        await feed(env, upd(1, message=msg("/post", uid)))
        await wrong_answers(env, uid)
        tgmock.sent_texts(env.main_bot).clear()
        await feed(env, upd(10, callback_query=cbq("verify:retry", uid)))
        joined = sent(env.main_bot)
        assert "Подождите" in joined
        assert texts.VERIFY_ASK not in joined  # новый пример не выдан

    async def test_retry_handler_respects_lock(self, env):
        """verify:retry, пройдя мимо middleware (состояние ещё активно)."""
        uid = 77
        await feed(env, upd(1, message=msg("/post", uid)))
        await wrong_answers(env, uid, n=2)  # осталась одна попытка, state жив
        async with env.sessions() as s:
            await repo.set_verify_lock(s, uid, COOLDOWN_SEC)
            await s.commit()
        await feed(env, upd(10, callback_query=cbq("verify:retry", uid)))
        assert "Подождите" in sent(env.main_bot)
        assert texts.VERIFY_ASK not in sent(env.main_bot)  # пример не выдан

    async def test_retry_after_cooldown_issues_new_task(self, env):
        uid = 77
        await feed(env, upd(1, message=msg("/post", uid)))
        await wrong_answers(env, uid)
        # сдвигаем блокировку в прошлое
        async with env.sessions() as s:
            u = await repo.get_user(s, uid)
            u.verify_locked_until = utcnow() - timedelta(seconds=1)
            await s.commit()
        tgmock.sent_texts(env.main_bot).clear()
        await feed(env, upd(10, callback_query=cbq("verify:retry", uid)))
        assert "Решите пример" in sent(env.main_bot)  # новый пример выдан

    async def test_answer_during_lock_refused(self, env):
        """verify_answer проверяет блокировку до сравнения ответа."""
        uid = 77
        from app.handlers.common import Verify

        async with env.sessions() as s:
            await repo.upsert_user(s, uid, "u77")  # пользователь есть, не верифицирован
            await s.commit()
        await set_state(env, uid, Verify.waiting_answer, {"vq": "2 + 2", "va": 4})
        async with env.sessions() as s:
            await repo.set_verify_lock(s, uid, COOLDOWN_SEC)
            await s.commit()
        await feed(env, upd(1, message=msg("4", uid)))
        joined = sent(env.main_bot)
        assert "Подождите" in joined
        assert texts.VERIFY_OK not in joined  # верный ответ не принят
        assert await get_state(env, uid) is None


# ---------------------------------------------------------------- 1.2 gate_check


class TestGateCheckSession:
    async def test_profile_user_gets_menu_not_role_choice(self, env):
        async with env.sessions() as s:
            await repo.set_candidate(s, 42, display_name="Анна", title="Dev",
                                     about="опыт работы", roles=["python"],
                                     levels=["middle"])
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("gate:check", 42)))
        joined = sent(env.main_bot)
        assert texts.GATE_OK in joined
        assert texts.MENU_CANDIDATE in joined
        assert texts.ROLE_CHOICE not in joined  # «Кто вы?» больше не показываем


# ---------------------------------------------------------------- 1.3 роль не затирает профиль


class TestRolePickKeepsProfiles:
    async def test_role_cand_with_profile_shows_edit_menu(self, env):
        async with env.sessions() as s:
            await repo.set_candidate(s, 42, display_name="Анна", title="Dev",
                                     about="опыт", roles=["python"],
                                     levels=["middle"], photo_blob=b"PHOTO")
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        assert texts.PROFILE_EXISTS_CAND in sent(env.main_bot)
        assert await get_state(env, 42) is None  # визард не запущен
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            await ensure_blobs(s, cand, "photo_blob")
            assert cand.photo_blob == b"PHOTO"  # данные не затёрты

    async def test_role_rec_with_profile_shows_edit_menu(self, env):
        async with env.sessions() as s:
            await repo.set_recruiter(s, 42, display_name="Натан", contact="@n")
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("role:rec", 42)))
        assert texts.PROFILE_EXISTS_REC in sent(env.main_bot)
        assert await get_state(env, 42) is None

    async def test_role_both_with_both_profiles_shows_edit_menu(self, env):
        async with env.sessions() as s:
            await repo.set_candidate(s, 42, display_name="Анна", title="Dev",
                                     about="опыт", roles=["python"], levels=["middle"])
            await repo.set_recruiter(s, 42, display_name="Натан", contact="@n")
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("role:both", 42)))
        assert texts.PROFILE_EXISTS_BOTH in sent(env.main_bot)
        assert await get_state(env, 42) is None

    async def test_role_both_only_cand_starts_recruiter_wizard(self, env):
        async with env.sessions() as s:
            await repo.set_candidate(s, 42, display_name="Анна", title="Dev",
                                     about="опыт", roles=["python"], levels=["middle"])
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("role:both", 42)))
        assert await get_state(env, 42) == RecW.name.state
        assert texts.REC_NAME in sent(env.main_bot)

    async def test_role_cand_without_profile_still_starts_wizard(self, env):
        """T5 + v2.2 T5: вход в визард кандидата — через экран согласия;
        после «Согласен» — быстрый старт: сразу выбор ролей (Шаг 1/3),
        имя берётся из Telegram (шаг CandW.name пропускается)."""
        await feed(env, upd(1, callback_query=cbq("role:cand", 42)))
        assert await get_state(env, 42) == CandW.consent.state
        assert texts.CONSENT_ASK in sent(env.main_bot)
        assert "cand_consent:yes" in markup_datas(env.main_bot)
        assert "cand_consent:no" in markup_datas(env.main_bot)
        await feed(env, upd(2, callback_query=cbq("cand_consent:yes", 42)))
        assert await get_state(env, 42) == CandW.roles.state
        assert texts.CAND_ROLES in sent(env.main_bot)
        assert texts.CAND_NAME not in sent(env.main_bot)  # шаг имени пропущен


# ---------------------------------------------------------------- 1.4 гейт


class TestGateRestrictedAndNegCache:
    def _bot(self, status: str, is_member=None):
        async def get_chat_member(chat_id, user_id):
            return SimpleNamespace(status=status, is_member=is_member)
        return SimpleNamespace(get_chat_member=get_chat_member)

    async def test_restricted_with_is_member_ok(self):
        gate = Gate("chan", "chat", cache_sec=300)
        assert await gate.check(self._bot("restricted", is_member=True), 1)

    async def test_restricted_without_is_member_fail(self):
        gate = Gate("chan", "chat", cache_sec=300)
        assert not await gate.check(self._bot("restricted", is_member=False), 1)
        assert not await gate.check(self._bot("restricted"), 1)

    def test_runner_passes_neg_cache_from_config(self):
        """runner прокидывает GATE_NEG_CACHE_SEC в Gate (раньше игнорировался)."""
        from app import runner

        assert "neg_cache_sec=cfg.gate_neg_cache_sec" in inspect.getsource(runner.main)


# ---------------------------------------------------------------- 1.5 репорты


async def approved_vacancy(sessions, external_id="tg:rp/1") -> int:
    async with sessions() as s:
        v = await repo.insert_parsed_vacancy(s, make_pv(external_id=external_id))
        await repo.decide_vacancy(s, v.id, True, ADMIN)
        await s.commit()
        return v.id


class TestVacancyReports:
    async def test_repo_dedup_same_user(self, session):
        # T6: FK на PostgreSQL строгие — нужны реальные пользователи и
        # вакансия (SQLite FK не проверял, поэтому раньше с этим прощало)
        await repo.upsert_user(session, 42, "u42")
        await repo.upsert_user(session, 43, "u43")
        v = await repo.insert_parsed_vacancy(session, make_pv())
        rep = await repo.add_vacancy_report(session, 42, v.id, "спам")
        assert rep is not None
        assert await repo.add_vacancy_report(session, 42, v.id, "ещё спам") is None
        assert await repo.add_vacancy_report(session, 43, v.id, "спам") is not None

    async def test_duplicate_report_answered(self, env):
        vid = await approved_vacancy(env.sessions)
        await feed(env, upd(1, callback_query=cbq(f"repv:{vid}:spam", 42)))
        await feed(env, upd(2, callback_query=cbq(f"repv:{vid}:spam", 42)))
        answers = cb_answers(env.main_bot)
        assert texts.REPORT_DUP in answers  # второй репорт отклонён
        async with env.sessions() as s:
            assert len(await repo.open_vacancy_reports(s)) == 1

    async def test_alert_carries_report_id_and_buttons(self, env):
        vid = await approved_vacancy(env.sessions)
        await feed(env, upd(1, callback_query=cbq(f"repv:{vid}:spam", 42)))
        async with env.sessions() as s:
            rep = (await repo.open_vacancy_reports(s))[0][0]
        alerts = tgmock.calls_of(env.admin_bot, SendMessage)
        assert alerts, "алерт ушёл в предложку"
        assert f"Репорт #{rep.id}" in alerts[-1].text
        datas = {b.callback_data for row in alerts[-1].reply_markup.inline_keyboard
                 for b in row}
        assert {f"rpv:{rep.id}:hide", f"rpv:{rep.id}:dismiss"} <= datas

    async def test_rpv_hide_hides_vacancy_and_closes_all(self, env):
        vid = await approved_vacancy(env.sessions)
        async with env.sessions() as s:
            await repo.upsert_user(s, 43, "u43")  # T6: FK на PG
            rep1 = await repo.add_vacancy_report(s, 42, vid, "спам")
            await repo.add_vacancy_report(s, 43, vid, "мошенничество")
            await s.commit()
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            5, callback_query=cbq(f"rpv:{rep1.id}:hide", ADMIN)))
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "rejected"
            assert v.rejection_note == "закрыт по репорту"
            assert await repo.open_vacancy_reports(s) == []  # оба репорта закрыты
        assert tgmock.calls_of(env.admin_bot, EditMessageReplyMarkup)  # кнопки сняты

    async def test_rpv_dismiss_closes_only_one(self, env):
        vid = await approved_vacancy(env.sessions)
        async with env.sessions() as s:
            await repo.upsert_user(s, 43, "u43")  # T6: FK на PG
            rep1 = await repo.add_vacancy_report(s, 42, vid, "спам")
            rep2 = await repo.add_vacancy_report(s, 43, vid, "мошенничество")
            await s.commit()
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            5, callback_query=cbq(f"rpv:{rep1.id}:dismiss", ADMIN)))
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"  # вакансия не тронута
            open_ids = {rep.id for rep, _ in await repo.open_vacancy_reports(s)}
            assert open_ids == {rep2.id}

    async def test_rpv_buttons_admin_only(self, env):
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            5, callback_query=cbq("rpv:999:hide", 42)))
        assert "Только для админа" in cb_answers(env.admin_bot)


class TestResumeReports:
    async def seed_candidate(self, sessions, uid=100) -> int:
        async with sessions() as s:
            await repo.upsert_user(s, uid, f"u{uid}")
            await repo.set_candidate(s, uid, display_name="Миша", title="QA",
                                     about="опыт", roles=["qa"], levels=["middle"])
            await s.commit()
        return uid

    async def test_rpr_hide_deactivates_candidate(self, env):
        cid = await self.seed_candidate(env.sessions)
        async with env.sessions() as s:
            rep = await repo.add_resume_report(s, 42, cid, "спам")
            await s.commit()
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            5, callback_query=cbq(f"rpr:{rep.id}:hide", ADMIN)))
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, cid)
            assert cand.active is False
            assert await repo.open_resume_reports(s) == []

    async def test_rpr_dismiss_closes_only_report(self, env):
        cid = await self.seed_candidate(env.sessions)
        async with env.sessions() as s:
            rep = await repo.add_resume_report(s, 42, cid, "спам")
            await s.commit()
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            5, callback_query=cbq(f"rpr:{rep.id}:dismiss", ADMIN)))
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, cid)
            assert cand.active is True  # анкета не тронута
            assert await repo.open_resume_reports(s) == []

    async def test_resolve_r_command_hides_candidate(self, env):
        cid = await self.seed_candidate(env.sessions)
        async with env.sessions() as s:
            rep = await repo.add_resume_report(s, 42, cid, "спам")
            await s.commit()
        await feed(env, upd(1, message=msg(f"/resolve_r {rep.id}", ADMIN)))
        assert f"Репорт #{rep.id} закрыт" in sent(env.main_bot)
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, cid)
            assert cand.active is False
            assert await repo.open_resume_reports(s) == []

    async def test_adm_reports_lists_both_kinds(self, env):
        vid = await approved_vacancy(env.sessions)
        cid = await self.seed_candidate(env.sessions)
        async with env.sessions() as s:
            await repo.upsert_user(s, 43, "u43")  # T6: FK на PG
            vrep = await repo.add_vacancy_report(s, 42, vid, "спам")
            rrep = await repo.add_resume_report(s, 43, cid, "мошенничество")
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("adm:reports", ADMIN)))
        joined = sent(env.main_bot)
        assert f"#{vrep.id} (вакансия)" in joined
        assert f"#{rrep.id} (анкета)" in joined
        assert "/resolve_r" in joined


class TestAutohide:
    async def verify_users(self, env, uids):
        async with env.sessions() as s:
            for uid in uids:
                await repo.upsert_user(s, uid, f"u{uid}")
                await repo.set_verified(s, uid)
            await s.commit()

    async def test_threshold_reached_autohides_and_alerts(self, env):
        await self.verify_users(env, (43, 44))
        vid = await approved_vacancy(env.sessions)
        for uid in (42, 43, 44):
            await feed(env, upd(uid, callback_query=cbq(f"repv:{vid}:spam", uid)))
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            # B7: автоскрытие ставит hidden (не rejected) — модератор может вернуть
            assert v.status == "hidden"
            assert v.rejection_note == "авто: жалобы"
        assert "скрыта автоматически" in sent(env.admin_bot)

    async def test_below_threshold_no_autohide(self, env):
        await self.verify_users(env, (43, 44))
        vid = await approved_vacancy(env.sessions)
        for uid in (42, 43):
            await feed(env, upd(uid, callback_query=cbq(f"repv:{vid}:spam", uid)))
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"

    async def test_threshold_zero_disables_autohide(self, env):
        env.ctx.cfg = replace(env.ctx.cfg, report_autohide_threshold=0)
        await self.verify_users(env, (43, 44))
        vid = await approved_vacancy(env.sessions)
        for uid in (42, 43, 44):
            await feed(env, upd(uid, callback_query=cbq(f"repv:{vid}:spam", uid)))
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"


# ---------------------------------------------------------------- 1.6 надгробия TTL


class TestTombstones:
    async def test_ttl_deleted_vacancy_not_returned_by_source(self, sessions):
        pv = parse_vacancy_text(
            "Senior Dev\nУдалённо, 1000$\nОпыт 2 года. Писать: @hr_old",
            source="channel:x", external_id="tg:old/1",
            posted_at_iso="2020-01-01T00:00:00")
        async with sessions() as s:
            assert await repo.insert_parsed_vacancy(s, pv) is not None
            await s.commit()
        async with sessions() as s:
            assert await repo.delete_expired_vacancies(s, ttl_days=21) == 1
            await s.commit()
        # external_id помечен надгробием: вакансия не «воскреснет» из каталога
        async with sessions() as s:
            assert await repo.vacancy_exists(s, "tg:old/1") is True
            assert await repo.insert_parsed_vacancy(s, pv) is None

    async def test_old_tombstones_purged(self, sessions):
        async with sessions() as s:
            s.add(SeenExternalId(external_id="x:stale",
                                 seen_at=utcnow() - timedelta(days=91)))
            s.add(SeenExternalId(external_id="x:fresh",
                                 seen_at=utcnow() - timedelta(days=10)))
            await s.commit()
        async with sessions() as s:
            await repo.delete_expired_vacancies(s, ttl_days=21, tombstone_days=90)
            await s.commit()
        async with sessions() as s:
            assert await repo.vacancy_exists(s, "x:stale") is False
            assert await repo.vacancy_exists(s, "x:fresh") is True

    async def test_big_list_deleted_in_chunks(self, sessions, monkeypatch):
        """T4: DELETE идут кусками по _IN_CHUNK id (у asyncpg предел 32767
        параметров на запрос). 5 просроченных вакансий с лайками, репортами
        и доставками при _IN_CHUNK=2 удаляются целиком, надгробия — для
        всех 5."""
        from app.models import SentVacancy, Vacancy, VacancyLike, VacancyReport

        monkeypatch.setattr(repo, "_IN_CHUNK", 2)
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")  # T6: FK на PG — лайк от живого юзера
            for i in range(5):
                v = await repo.insert_parsed_vacancy(s, parse_vacancy_text(
                    f"Senior Dev #{i}\nУдалённо, 1000$\nОпыт 2 года. "
                    f"Писать: @hr_old_{i}",
                    source="channel:x", external_id=f"tg:old/{i}",
                    posted_at_iso="2020-01-01T00:00:00"))
                s.add(VacancyLike(user_id=42, vacancy_id=v.id))
                s.add(VacancyReport(user_id=42, vacancy_id=v.id, reason="spam"))
                s.add(SentVacancy(user_id=42, vacancy_id=v.id))
            await s.commit()
        async with sessions() as s:
            removed = await repo.delete_expired_vacancies(s, ttl_days=21)
            await s.commit()
            assert removed == 5
        async with sessions() as s:
            assert await s.scalar(
                select(func.count()).select_from(Vacancy)) == 0
            assert await s.scalar(
                select(func.count()).select_from(VacancyLike)) == 0
            assert await s.scalar(
                select(func.count()).select_from(VacancyReport)) == 0
            assert await s.scalar(
                select(func.count()).select_from(SentVacancy)) == 0
            for i in range(5):
                assert await repo.vacancy_exists(s, f"tg:old/{i}") is True

    async def test_hirify_pass_skips_stale_cards(self, cfg, sessions, monkeypatch):
        from worker.hirify import Card, ContactsResult, TGContact
        from worker.main import Worker

        async def _no_sleep(sec):
            return None

        monkeypatch.setattr("worker.main.asyncio.sleep", _no_sleep)

        fresh = Card(vacancy_id=1, slug="fresh", title="Менеджер",
                     tldr="Свежая вакансия на русском", source="telegram",
                     created_at=utcnow().isoformat())
        stale = Card(vacancy_id=2, slug="stale", title="Менеджер",
                     tldr="Старая вакансия на русском", source="telegram",
                     created_at=(utcnow() - timedelta(days=30)).isoformat())
        nodate = Card(vacancy_id=3, slug="nodate", title="Аналитик",
                      tldr="Вакансия без даты на русском", source="telegram",
                      created_at="")

        class FakeClient:
            cookie = "sess"
            detail_calls: list[str] = []

            async def fetch_catalog(self, params):
                return [fresh, stale, nodate]

            async def fetch_detail(self, slug):
                self.detail_calls.append(slug)
                return {"clear_text": "Полный текст вакансии на русском языке"}

            async def fetch_contacts(self, slug):
                return ContactsResult(contacts=(
                    TGContact("username", "hr_x", "@hr_x",
                              "https://t.me/hr_x", "reveal"),))

        w = Worker(cfg, channel_pause=0)
        client = FakeClient()
        w._hirify = client

        async def _fake_ensure():
            return client

        w._ensure_hirify_logged_in = _fake_ensure
        async with sessions() as s:
            await w.hirify_pass(s)
            await s.commit()
        assert "stale" not in client.detail_calls  # старьё не дёргаем
        async with sessions() as s:
            ids = {v.external_id for v in await repo.pending_unpushed(s)}
        assert {"hirify:1", "hirify:3"} <= ids  # свежая и бездатная взяты
        assert "hirify:2" not in ids


# ---------------------------------------------------------------- 1.7 изоляция стадий


class TestRunOnceIsolation:
    async def test_hirify_failure_keeps_channels_result(self, cfg, sessions):
        from worker.main import Worker

        cfg = replace(cfg, hirify_password="x")
        fresh = utcnow().isoformat()
        posts = [{"id": 3, "created_at": fresh,
                  "text": "Senior Python Developer\nУдалённо, 3000-5000$\n"
                          "Опыт от 3 лет, Django. Отклик: @hr_test"}]

        class FakeChannels:
            async def fetch_posts(self, name, **kwargs):
                return posts if name == "test_jobs" else []

        async def boom(s):
            raise RuntimeError("hirify упал")

        w = Worker(cfg, channel_pause=0)
        w.channels = FakeChannels()
        w.hirify_pass = boom
        async with sessions() as s:
            await repo.add_channel(s, "test_jobs")
            # v1.2: канал не на первом чтении — иначе первый проход
            # поставил бы только курсор и hirify-изоляция не проверялась бы
            await repo.set_channel_cursor(s, "test_jobs", 2)
            await s.commit()
        await w.run_once()
        async with sessions() as s:
            vacs = await repo.pending_unpushed(s)
            assert len(vacs) == 1  # каналы сохранены, hirify их не откатил
            ch = [c for c in await repo.list_channels(s)
                  if c.name == "test_jobs"][0]
            assert ch.last_post_id == 3  # курсор тоже

    async def test_channels_failure_keeps_cleanup(self, cfg, sessions):
        from worker.main import Worker

        async def boom(s):
            raise RuntimeError("каналы упали")

        async def noop(s):
            return None

        w = Worker(replace(cfg, hirify_password="x"), channel_pause=0)
        w.channels_pass = boom
        w.hirify_pass = noop  # без сети: стадия просто проходит успешно
        async with sessions() as s:
            old = parse_vacancy_text(
                "Senior Dev\nУдалённо, 1000$\nОпыт 2 года. Писать: @hr_old",
                source="channel:x", external_id="tg:old/9",
                posted_at_iso="2020-01-01T00:00:00")
            await repo.insert_parsed_vacancy(s, old)
            await s.commit()
        await w.run_once()
        async with sessions() as s:
            assert await repo.pending_unpushed(s) == []  # уборка прошла


# ---------------------------------------------------------------- 1.8 подпись канала


class TestChannelSignature:
    def test_extra_blocklist_excludes_username(self):
        # v2.3 T4: строка-подписка («Подписывайтесь @x») — футер и без
        # блоклиста контактом не считается, поэтому блоклист проверяем на
        # обычном упоминании с признаком контакта
        text = ("Senior Python Developer\nУдалённо, 3000$.\n"
                "Опыт от 3 лет.\nПисать: @my_channel")
        pv_free = parse_vacancy_text(text, source="x", external_id="x:1")
        assert pv_free.has_direct_contact  # без блоклиста упоминание — «контакт»
        pv_blocked = parse_vacancy_text(text, source="x", external_id="x:2",
                                        extra_blocklist=frozenset({"my_channel"}))
        assert not pv_blocked.has_direct_contact

    async def channels_worker(self, cfg, sessions, posts, names):
        from worker.main import Worker

        # v1.2: канал не «на первом чтении» — курсор ниже минимального id
        # постов (иначе первый проход поставил бы только курсор и ничего
        # не вставил); посты в тестах стартуют с id >= 2
        seed = min(p["id"] for p in posts) - 1
        for name in names:
            async with sessions() as s:
                await repo.add_channel(s, name)
                await repo.set_channel_cursor(s, name, seed)
                await s.commit()

        class FakeChannels:
            async def fetch_posts(self, name, **kwargs):
                return posts if name == names[0] else []

        w = Worker(cfg, channel_pause=0)
        w.channels = FakeChannels()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            return {v.external_id: v for v in await repo.pending_unpushed(s)}

    async def test_own_channel_signature_not_a_contact(self, cfg, sessions):
        fresh = utcnow().isoformat()
        posts = [
            {"id": 11, "created_at": fresh,
             "text": "Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 "
                     "лет, Django.\nПодписывайтесь @test_jobs"},
            {"id": 12, "created_at": fresh,
             "text": "Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 "
                     "лет, Django. Отклик: @hr_real @test_jobs"},
        ]
        vacs = await self.channels_worker(cfg, sessions, posts, ["test_jobs"])
        assert "tg:test_jobs/11" not in vacs  # только подпись канала — не контакт
        assert "tg:test_jobs/12" in vacs
        assert vacs["tg:test_jobs/12"].contact_value == "hr_real"

    async def test_other_channel_name_excluded(self, cfg, sessions):
        fresh = utcnow().isoformat()
        posts = [
            {"id": 21, "created_at": fresh,
             "text": "Middle QA\nУдалённо, 2000$\nОпыт от 2 лет, Selenium. "
                     "Вопросы: @other_jobs"},
        ]
        vacs = await self.channels_worker(cfg, sessions, posts,
                                          ["test_jobs", "other_jobs"])
        assert "tg:test_jobs/21" not in vacs  # упоминание чужого канала-источника


# ---------------------------------------------------------------- 1.9 даты и гонка на дубле


class TestInsertDatesAndRace:
    async def test_aware_datetime_converted_to_utc(self, session):
        pv = make_pv(external_id="tz:1")
        pv.posted_at_iso = "2026-12-01T12:00:00+05:00"
        v = await repo.insert_parsed_vacancy(session, pv)
        assert v.posted_at == datetime(2026, 12, 1, 7, 0, 0)

    async def test_naive_datetime_kept_as_utc(self, session):
        pv = make_pv(external_id="tz:2")
        pv.posted_at_iso = "2026-12-01T12:00:00"
        v = await repo.insert_parsed_vacancy(session, pv)
        assert v.posted_at == datetime(2026, 12, 1, 12, 0, 0)

    async def test_z_suffix_converted(self, session):
        pv = make_pv(external_id="tz:3")
        pv.posted_at_iso = "2026-12-01T12:00:00Z"
        v = await repo.insert_parsed_vacancy(session, pv)
        assert v.posted_at == datetime(2026, 12, 1, 12, 0, 0)

    async def test_race_duplicate_returns_none_and_session_alive(
            self, monkeypatch, session):
        """Проверка «есть ли дубль» соврала (гонка) — IntegrityError ловится,
        сессия остаётся рабочей."""
        from app import repo as repo_mod

        async def lie(s, external_id):
            return False

        monkeypatch.setattr(repo_mod, "vacancy_exists", lie)
        pv = make_pv(external_id="race:1")
        assert await repo.insert_parsed_vacancy(session, pv) is not None
        await session.commit()
        assert await repo.insert_parsed_vacancy(session, pv) is None  # гонка
        assert await repo.insert_parsed_vacancy(
            session, make_pv(external_id="race:2")) is not None  # сессия жива


# ---------------------------------------------------------------- 1.10 DbStorage + файлы


class TestDbStorage:
    async def test_state_and_data_roundtrip_cyrillic(self, sessions):
        storage = DbStorage(sessions)
        key = StorageKey(bot_id=1, chat_id=42, user_id=42)
        assert await storage.get_state(key) is None
        await storage.set_state(key, "CandW:name")
        assert await storage.get_state(key) == "CandW:name"
        await storage.set_data(key, {"name": "Анна Ковалёва", "attempts": 3})
        assert await storage.get_data(key) == {"name": "Анна Ковалёва",
                                               "attempts": 3}
        await storage.update_data(key, {"attempts": 2})
        assert (await storage.get_data(key))["attempts"] == 2
        await storage.set_state(key, None)
        assert await storage.get_state(key) is None
        await storage.close()

    async def test_unknown_key_empty(self, sessions):
        storage = DbStorage(sessions)
        key = StorageKey(bot_id=1, chat_id=1, user_id=1)
        assert await storage.get_state(key) is None
        assert await storage.get_data(key) == {}

    async def test_state_object_normalized(self, sessions):
        storage = DbStorage(sessions)
        key = StorageKey(bot_id=1, chat_id=42, user_id=42)
        await storage.set_state(key, CandW.name)  # State, не строка
        assert await storage.get_state(key) == CandW.name.state

    async def test_dispatcher_defaults_to_db_storage(self, env):
        assert isinstance(env.dp.storage, DbStorage)

    async def test_admin_dispatcher_uses_db_storage(self, env):
        """C4: FSM предложки — DbStorage: роли (mr_sel:*) переживают рестарт
        (раньше MemoryStorage терял их)."""
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        assert isinstance(adp.storage, DbStorage)

    async def test_wizard_survives_new_dispatcher(self, env):
        """Рестарт (новый диспетчер с новой DbStorage) не теряет анкету."""
        await set_state(env, 42, CandW.name, {"name": "Анна"})
        _detach_routers()
        from app.runner import build_dispatcher

        env.dp = build_dispatcher(env.ctx, Gate("ch", "chat"))
        assert await get_state(env, 42) == CandW.name.state
        fsm = await set_state(env, 42, None)
        assert (await fsm.get_data())["name"] == "Анна"


class TestWizardMediaFileIds:
    """A8: временных файлов на диске больше нет — в FSM только file_id,
    байты скачиваются один раз при сохранении профиля."""

    async def test_cv_keeps_only_file_id_in_fsm(self, env, tmp_path):
        await set_state(env, 42, CandW.cv)
        await feed(env, upd(1, message=doc_msg(42)))
        assert await get_state(env, 42) == CandW.links.state
        fsm = await set_state(env, 42, None)
        data = await fsm.get_data()
        assert "cv_blob" not in data
        assert "cv_path" not in data          # файлов на диске больше нет
        assert data.get("cv_file_id") == "doc-file"

    async def test_profile_gets_cv_bytes_downloaded_at_save(self, env):
        # v1.7 T7: байты CV обязаны совпадать с сигнатурой формата —
        # дефолтный фейк мока больше не проходит, даём настоящий PDF.
        # v2.2 T5: CV загружается в дополнении анкеты (после быстрого старта)
        tgmock.download_stream(env.main_bot, b"%PDF-1.4 fake-wizard\n")
        await run_cand_extra_full(env)
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            await ensure_blobs(s, cand, "cv_blob")
            # байты скачаны при сохранении и дошли до профиля
            assert cand.cv_blob == b"%PDF-1.4 fake-wizard\n"

    async def test_failed_download_keeps_file_id_without_blob(self, env,
                                                               monkeypatch):
        """Скачивание упало — профиль сохраняется с file_id и пустым блобом,
        пользователь ошибки не видит (A8)."""

        async def _boom(bot, file_id):
            return None

        from app.handlers import candidate as cand_mod
        monkeypatch.setattr(cand_mod, "_download", _boom)
        await run_cand_extra_full(env)
        async with env.sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            await ensure_blobs(s, cand, "cv_blob")
            assert cand.cv_blob is None
            assert cand.cv_file_id == "doc-file"

    async def test_no_temp_files_created(self, env, tmp_path):
        """Визард не создаёт файлов на диске (FILES_DIR удалён из конфига)."""
        assert not hasattr(env.ctx.cfg, "files_dir")
        before = set(tmp_path.rglob("*"))
        await run_candidate_wizard(env)
        await feed(env, upd(18, callback_query=cbq("fq:instant", 42)))
        after = set(tmp_path.rglob("*"))
        assert before == after
