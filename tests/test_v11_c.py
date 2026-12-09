"""Блок C (v1.1): продукт — продление вакансий, онбординг кандидата,
heartbeat воркера, DbStorage предложки.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import SendMessage

from app import repo
from app.models import utcnow
from app.runner import (
    _detach_routers, _notify_expiring_vacancies, build_admin_dispatcher,
    run_scheduler_tick,
)
from tests import tgmock
from tests.conftest import feed, set_state
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

ADMIN = 8111750343


async def _mk_recruiter(s, uid: int, contact: str = "@rec_ru"):
    await repo.upsert_user(s, uid, f"rec{uid}")
    await repo.set_verified(s, uid)
    await repo.set_recruiter(s, uid, display_name=f"R{uid}", contact=contact)


# ---------------------------------------------------------------- C1

class TestVacancyExtension:
    async def _approved_old(self, sessions, days: float = 15):
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:ext/1", title="Extend Python Dev",
                           posted_days_ago=days),
                author_user_id=50)
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
            return v.id

    async def test_extend_shifts_posted_at_only(self, sessions):
        """Продление сдвигает posted_at (TTL заново), не трогая approved_at
        и sent_vacancies (повторной рассылки нет) — C1."""
        vid = await self._approved_old(sessions)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            old_posted, old_approved = v.posted_at, v.approved_at
        async with sessions() as s:
            extended = await repo.extend_recruiter_vacancy(
                s, 50, vid, ttl_days=21, max_extensions=2)
            await s.commit()
        assert extended is not None
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.extensions == 1
            assert v.posted_at > old_posted
            assert (utcnow() - v.posted_at) < timedelta(minutes=1)
            assert v.approved_at == old_approved  # рассылка не повторяется

    async def test_third_extension_rejected(self, sessions):
        vid = await self._approved_old(sessions)
        async with sessions() as s:
            first = await repo.extend_recruiter_vacancy(
                s, 50, vid, ttl_days=21, max_extensions=2)
            await s.commit()
        assert first is not None
        async with sessions() as s:
            # второе продление: сдвинули возраст назад, чтобы не мешал TTL
            v = await repo.get_vacancy(s, vid)
            v.posted_at = utcnow() - timedelta(days=15)
            await s.commit()
        async with sessions() as s:
            second = await repo.extend_recruiter_vacancy(
                s, 50, vid, ttl_days=21, max_extensions=2)
            await s.commit()
        assert second is not None
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            v.posted_at = utcnow() - timedelta(days=15)
            await s.commit()
        async with sessions() as s:
            third = await repo.extend_recruiter_vacancy(
                s, 50, vid, ttl_days=21, max_extensions=2)
        assert third is None  # лимит VACANCY_MAX_EXTENSIONS=2 исчерпан

    async def test_foreign_vacancy_denied(self, sessions):
        vid = await self._approved_old(sessions)
        async with sessions() as s:
            await _mk_recruiter(s, 51)
            await s.commit()
        async with sessions() as s:
            assert await repo.extend_recruiter_vacancy(
                s, 51, vid, ttl_days=21, max_extensions=2) is None

    async def test_extend_button_in_my_vacancies(self, env, sessions):
        """Кнопка «Продлить» — только у approved старше 14 дней и с
        неизрасходованными продлениями (C1)."""
        vid = await self._approved_old(sessions, days=15)
        async with sessions() as s:
            young = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:ext/2", title="Young Python Dev",
                           posted_days_ago=2),
                author_user_id=50)
            await repo.decide_vacancy(s, young.id, True, 1)
            await s.commit()
        await feed(env, upd(1, message=msg("/myvacancies", 50)))
        datas = [b.callback_data for kb in tgmock.sent_markups(env.main_bot)
                 for row in kb.inline_keyboard for b in row]
        assert f"ext:{vid}" in datas          # старая approved — продлевается
        assert f"ext:{young.id}" not in datas  # молодая — рано
        # исчерпанные продления — кнопки нет
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            v.extensions = 2
            await s.commit()
        tgmock.calls_of(env.main_bot, SendMessage).clear()
        env.main_bot.session.calls.clear()
        await feed(env, upd(2, message=msg("/myvacancies", 50)))
        datas = [b.callback_data for kb in tgmock.sent_markups(env.main_bot)
                 for row in kb.inline_keyboard for b in row]
        assert f"ext:{vid}" not in datas

    async def test_expiring_notification_once(self, env, sessions):
        """До TTL-удаления ≤ 3 дней → уведомление автору с кнопкой «Продлить»,
        ровно один раз на вакансию (KV exp_warn) — C1."""
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:exp/1", title="Expiring Python Dev",
                           posted_days_ago=19),  # осталось 2 дня ≤ 3
                author_user_id=50)
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
        async with sessions() as s:
            await _notify_expiring_vacancies(env.ctx, s)
            await _notify_expiring_vacancies(env.ctx, s)  # второй раз — молча
        notes = [t for t in tgmock.sent_texts(env.main_bot)
                 if "скоро удалится" in t]
        assert len(notes) == 1
        urls = [b.callback_data for kb in tgmock.sent_markups(env.main_bot)
                for row in kb.inline_keyboard for b in row
                if b.callback_data and b.callback_data.startswith("ext:")]
        assert urls == [f"ext:{v.id}"]

    async def test_scheduler_12msk_notifies_expiring(self, env, sessions,
                                                     monkeypatch):
        """Интеграция: в блоке 12:00 МСК планировщик шлёт уведомление."""
        from app import runner

        msk = datetime.now(ZoneInfo("Europe/Moscow")).replace(hour=12,
                                                               minute=5)
        monkeypatch.setattr(runner, "_msk_now", lambda: msk)
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:exp/2", title="TTL Python Dev",
                           posted_days_ago=20),  # остался 1 день
                author_user_id=50)
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
        await run_scheduler_tick(env.ctx)
        assert any("скоро удалится" in t for t in tgmock.sent_texts(env.main_bot))

    async def test_cleanup_catches_up_after_noon_window(self, env, sessions,
                                                        monkeypatch):
        """v1.4: уборка/уведомления привязаны окном «≥ 12:00 МСК и сегодня
        ещё не убирали», а не точному часу: бот, лежавший в 12:xx, догоняет
        их в 18:40 тем же днём (kv-маркер), и второй раз не повторяет."""
        from app import runner

        msk = datetime.now(ZoneInfo("Europe/Moscow")).replace(hour=18,
                                                               minute=40)
        assert msk.hour >= 12
        monkeypatch.setattr(runner, "_msk_now", lambda: msk)
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:exp/3", title="Late Python Dev",
                           posted_days_ago=20),
                author_user_id=50)
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
        await run_scheduler_tick(env.ctx)
        assert any("скоро удалится" in t for t in tgmock.sent_texts(env.main_bot))
        today = msk.strftime("%Y-%m-%d")
        async with sessions() as s:
            assert await repo.kv_get(s, "cleanup_last_day") == today
        # второй тик тем же днём — маркер стоит, повтора нет
        env.main_bot.session.calls.clear()
        await run_scheduler_tick(env.ctx)
        assert not any("скоро удалится" in t
                       for t in tgmock.sent_texts(env.main_bot))

    async def test_cleanup_before_noon_skipped(self, env, sessions,
                                               monkeypatch):
        """До полудня уборки нет: маркер не ставится, уведомления не уходят."""
        from app import runner

        msk = datetime.now(ZoneInfo("Europe/Moscow")).replace(hour=11,
                                                               minute=30)
        monkeypatch.setattr(runner, "_msk_now", lambda: msk)
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:exp/4", title="Noon Python Dev",
                           posted_days_ago=20),
                author_user_id=50)
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
        await run_scheduler_tick(env.ctx)
        assert not any("скоро удалится" in t
                       for t in tgmock.sent_texts(env.main_bot))
        async with sessions() as s:
            assert await repo.kv_get(s, "cleanup_last_day") is None


# ---------------------------------------------------------------- C2

class TestOnboarding:
    async def test_name_button_skips_step(self, env):
        """Кнопка «Я — <имя из Telegram>» берёт имя из профиля и ведёт на
        шаг должности (C2)."""
        from app.handlers.candidate import CandW
        await set_state(env, 42, CandW.name)
        await feed(env, upd(1, callback_query=cbq("cand_name:tg", 42)))
        from tests.conftest import get_state
        assert await get_state(env, 42) == CandW.title.state
        key = StorageKey(bot_id=env.main_bot.id, chat_id=42, user_id=42)
        data = await env.dp.storage.get_data(key)
        assert data["name"] == "Тест"  # first_name из мока tgmock

    async def test_about_min_60(self, env):
        """CAND_ABOUT_MIN=60: 59 символов отклоняются, 60 проходят (C2)."""
        from app.handlers.candidate import CandW
        await set_state(env, 42, CandW.about)
        await feed(env, upd(1, message=msg("а" * 59, 42)))
        assert any("из 60" in t for t in tgmock.sent_texts(env.main_bot))
        from tests.conftest import get_state
        assert await get_state(env, 42) == CandW.about.state  # остались
        await feed(env, upd(2, message=msg("б" * 60, 42)))
        assert await get_state(env, 42) == CandW.cv.state  # шаг пройден

    async def test_about_min_configurable(self, env, monkeypatch):
        """Порог настраивается: CAND_ABOUT_MIN=10 пропускает короткий текст."""
        from app.handlers.candidate import CandW
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "cand_about_min": 10})
        await set_state(env, 42, CandW.about)
        await feed(env, upd(1, message=msg("коротко о себе", 42)))
        from tests.conftest import get_state
        assert await get_state(env, 42) == CandW.cv.state


# ---------------------------------------------------------------- C3

class TestWorkerHeartbeat:
    async def test_run_once_writes_heartbeat_and_stats(self, cfg, sessions,
                                                       monkeypatch):
        from worker.main import Worker

        async with sessions() as s:
            await repo.add_channel(s, "hb_test")
            await s.commit()

        fresh = utcnow().isoformat()[:19]
        posts = [{"id": 1, "created_at": fresh,
                  "text": "Senior Python Developer\nУдалённо, 3000-5000$\n"
                          "Опыт от 3 лет, Django. Отклик: @hr_hb"}]

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                return posts if name == "hb_test" else []

            async def close(self):
                pass

        w = Worker(cfg, channel_pause=0)

        async def fake_list(s, *, enabled=None):
            # перечитываем из БД: после первого прохода курсор уже не 0
            fresh_ch = await repo.get_channel(s, "hb_test")
            return [fresh_ch]

        monkeypatch.setattr(repo, "list_channels", fake_list)
        w.channels = FakeClient()
        # первый проход: первое чтение (только курсор)
        stats0 = await w.run_once()
        assert stats0["channels"] == 0
        # второй проход: пост новее курсора — вакансия вставлена
        posts.append({"id": 2, "created_at": fresh,
                      "text": "Middle QA Engineer\nГибрид, 200к руб.\n"
                              "Опыт от 2 лет, Selenium, pytest. Обязанности: "
                              "тестирование сервиса. Писать: @qa_hb"})
        stats = await w.run_once()
        assert stats["channels"] == 1
        async with sessions() as s:
            hb = await repo.kv_get(s, "worker_heartbeat")
            assert hb and datetime.fromisoformat(hb)
            raw = await repo.kv_get(s, "worker_last_stats")
            assert json.loads(raw)["channels"] == 1
        await w.stop()

    async def test_stale_heartbeat_alerts_once(self, env, sessions):
        """Старый пульс → один алерт; повторный тик в течение 6 часов молчит
        (C3)."""
        # WORKER_INTERVAL_MIN из локального .env не должен влиять: фиксируем 15
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "worker_interval_min": 15})
        stale = (datetime.now(timezone.utc)
                 - timedelta(minutes=120)).isoformat()
        async with sessions() as s:
            await repo.kv_set(s, "worker_heartbeat", stale)
            await s.commit()
        await run_scheduler_tick(env.ctx)
        alerts = [t for t in tgmock.sent_texts(env.admin_bot)
                  if "не выходит на связь" in t]
        assert len(alerts) == 1
        await run_scheduler_tick(env.ctx)  # в течение 6 часов — молча
        alerts = [t for t in tgmock.sent_texts(env.admin_bot)
                  if "не выходит на связь" in t]
        assert len(alerts) == 1

    async def test_fresh_heartbeat_no_alert(self, env, sessions):
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__, "worker_interval_min": 15})
        fresh = datetime.now(timezone.utc).isoformat()
        async with sessions() as s:
            await repo.kv_set(s, "worker_heartbeat", fresh)
            await s.commit()
        await run_scheduler_tick(env.ctx)
        assert not any("не выходит на связь" in t
                       for t in tgmock.sent_texts(env.admin_bot))

    async def test_admin_stats_worker_line(self, sessions):
        """В статистике — «Воркер: последний проход N мин назад, +X» (C3)."""
        hb = (datetime.now(timezone.utc)
              - timedelta(minutes=5)).isoformat()
        async with sessions() as s:
            await repo.kv_set(s, "worker_heartbeat", hb)
            await repo.kv_set(s, "worker_last_stats",
                              json.dumps({"channels": 2, "hirify": 1,
                                          "skipped": 4}))
            await s.commit()
        from app.handlers.admin import render_stats
        async with sessions() as s:
            stats = await repo.admin_stats(s)
        assert stats["worker_min_ago"] is not None
        assert stats["worker_min_ago"] <= 6
        assert stats["worker_inserted"] == 3
        assert "Воркер: последний проход" in render_stats(stats)
        assert "+3 вакансий" in render_stats(stats)


# ---------------------------------------------------------------- C4

class TestAdminDbStorage:
    async def test_roles_survive_dispatcher_rebuild(self, env, sessions):
        """C4: выбранные в предложке роли живут в DbStorage — пересоздание
        диспетчера (рестарт) их не теряет."""
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:c4/1", title="Storage Dev"))
            await s.commit()
            vid = v.id
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, callback_query=cbq(f"mro:{vid}", ADMIN,
                                  message=msg("card", ADMIN))))
        await adp.feed_update(env.admin_bot, upd(
            2, callback_query=cbq(f"mr:{vid}:python:0", ADMIN,
                                  message=msg("roles", ADMIN))))
        # «рестарт» — новый диспетчер поверх того же хранилища
        _detach_routers()
        adp2 = build_admin_dispatcher(env.ctx)
        key = StorageKey(bot_id=env.admin_bot.id, chat_id=ADMIN, user_id=ADMIN)
        data = await adp2.storage.get_data(key)
        assert data.get(f"mr_sel:{vid}") == ["python"]
        # и новый диспетчер ими пользуется: «Готово» сохраняет роль
        await adp2.feed_update(env.admin_bot, upd(
            3, callback_query=cbq(f"mrd:{vid}", ADMIN,
                                  message=msg("roles", ADMIN))))
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert "python" in (v.roles or [])
