"""v2.0 T6: автодоверие каналов.

repo.channel_trusted: человеческих решений (decided_by != 0, автоодобрения
воркера не считаются) ≥ MIN_DECIDED и доля одобрений ≥ MIN_RATE за окно
AUTO_TRUST_DAYS. Воркер: доверенный канал + чистый по скам-маркерам текст
→ сразу approved; скам-маркеры → pending как раньше; флаг выключен →
прежнее поведение. Панель каналов помечает доверенные 🤝.
"""
from __future__ import annotations

import logging
from dataclasses import replace

from aiogram.methods import EditMessageText
from sqlalchemy import select

from app import repo
from app.models import Vacancy, utcnow
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

ADMIN = 8111750343
CH = "trust_jobs"

VACANCY_TEXT = ("Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 лет, "
                "Django, PostgreSQL. Обязанности: разработка сервиса. "
                "Отклик: @hr_t6")
# 3 балла («быстрые деньги»): ≥ SCAM_FLAG_SCORE (флаг), но < SCAM_BLOCK_SCORE —
# пост проходит скам-фильтр и попадает в модерацию, а не дропается
SCAM_TEXT = ("Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 лет, "
             "Django, PostgreSQL. Обязанности: разработка сервиса. "
             "Быстрый заработок, лёгкие деньги на старте. "
             "Отклик: @hr_t6")


async def seed_history(sessions, name: str, approved: int, rejected: int,
                       auto: int = 0) -> None:
    """История решений по каналу: approved/rejected человеком (ADMIN),
    auto — автоодобрения воркера (decided_by=0)."""
    async with sessions() as s:
        for i in range(approved):
            v = await repo.insert_parsed_vacancy(s, make_pv(
                external_id=f"tg:{name}/a{i}", source=f"channel:{name}"))
            await repo.decide_vacancy(s, v.id, True, ADMIN)
        for i in range(rejected):
            v = await repo.insert_parsed_vacancy(s, make_pv(
                external_id=f"tg:{name}/r{i}", source=f"channel:{name}"))
            await repo.decide_vacancy(s, v.id, False, ADMIN)
        for i in range(auto):
            await repo.insert_parsed_vacancy(
                s, make_pv(external_id=f"tg:{name}/z{i}",
                           source=f"channel:{name}"),
                auto_approve=True)
        await s.commit()


async def _fetch_by_external(sessions, external_id: str) -> Vacancy | None:
    async with sessions() as s:
        return await s.scalar(
            select(Vacancy).where(Vacancy.external_id == external_id))


def _mk_worker(cfg, posts):
    from worker.main import Worker

    class FakeClient:
        async def fetch_posts(self, name, **kwargs):
            return posts if name == CH else []

    w = Worker(cfg, channel_pause=0)
    w.channels = FakeClient()
    return w


class TestChannelTrusted:
    async def test_v20_t6_not_enough_decisions(self, sessions):
        """v2.0 T6: 19 решений — ниже MIN_DECIDED=20, не доверен."""
        await seed_history(sessions, CH, 19, 0)
        async with sessions() as s:
            assert not await repo.channel_trusted(
                s, CH, days=30, min_decided=20, min_rate=0.9)

    async def test_v20_t6_rate_below_threshold(self, sessions):
        """v2.0 T6: 25 решений, но одобрений 0.8 < 0.9 — не доверен."""
        await seed_history(sessions, CH, 20, 5)
        async with sessions() as s:
            assert not await repo.channel_trusted(
                s, CH, days=30, min_decided=20, min_rate=0.9)

    async def test_v20_t6_auto_approved_do_not_count(self, sessions):
        """v2.0 T6: 30 автоодобрений (decided_by=0) не влияют — не доверен."""
        await seed_history(sessions, CH, 0, 0, auto=30)
        async with sessions() as s:
            decided, rate = await repo.channel_trust_stats(s, CH, days=30)
        assert decided == 0
        async with sessions() as s:
            assert not await repo.channel_trusted(
                s, CH, days=30, min_decided=20, min_rate=0.9)

    async def test_v20_t6_trusted_ok(self, sessions):
        """v2.0 T6: 25 решений, 24 одобрено (0.96 ≥ 0.9) — доверен."""
        await seed_history(sessions, CH, 24, 1)
        async with sessions() as s:
            assert await repo.channel_trusted(
                s, CH, days=30, min_decided=20, min_rate=0.9)


class TestScamCheck:
    def test_v20_t6_clean_text_score_zero(self):
        from app.scam import scam_check

        assert scam_check(VACANCY_TEXT).score == 0

    def test_v20_t6_scam_rules_scored(self):
        """v2.0 T6: app.scam (v1.4) — «быстрые деньги» даёт флаговые 3
        балла: < SCAM_BLOCK_SCORE, ≥ SCAM_FLAG_SCORE."""
        from app.scam import SCAM_BLOCK_SCORE, SCAM_FLAG_SCORE, scam_check

        res = scam_check(SCAM_TEXT)
        assert SCAM_FLAG_SCORE <= res.score < SCAM_BLOCK_SCORE
        assert "быстрые деньги" in res.reasons


class TestWorkerAutoTrust:
    async def _two_passes(self, cfg, sessions, text):
        """Первый проход — курсор, второй — вставка нового поста."""
        fresh = utcnow().isoformat()[:19]
        posts = [{"id": 3, "created_at": fresh, "text": text}]
        w = _mk_worker(cfg, posts)
        async with sessions() as s:
            await repo.add_channel(s, CH)
            await s.commit()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        posts.append({"id": 5, "created_at": fresh, "text": text})
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        await w.engine.dispose()  # без ResourceWarning
        return await _fetch_by_external(sessions, f"tg:{CH}/5")

    async def test_v20_t6_trusted_clean_post_approved(self, cfg, sessions,
                                                      caplog):
        """v2.0 T6: доверен + score 0 + роли → сразу approved (decided_by=0)."""
        from worker.main import Worker  # noqa: F401 — прогрев импорта

        await seed_history(sessions, CH, 24, 1)
        cfg2 = replace(cfg, auto_trust_enabled=True)
        with caplog.at_level(logging.INFO, logger="otw.worker"):
            vac = await self._two_passes(cfg2, sessions, VACANCY_TEXT)
        assert vac is not None
        assert vac.status == "approved"
        assert vac.decided_by == 0
        assert vac.roles  # python — автоодобрению нужны роли
        infos = [r.getMessage() for r in caplog.records
                 if r.levelname == "INFO" and "otw.worker" in r.name]
        assert any("автодоверие" in m and "решений" in m for m in infos)

    async def test_v20_t6_trusted_scam_post_pending(self, cfg, sessions):
        """v2.0 T6: доверен, но скам-маркеры (score>0) → pending, человеку."""
        await seed_history(sessions, CH, 24, 1)
        cfg2 = replace(cfg, auto_trust_enabled=True)
        vac = await self._two_passes(cfg2, sessions, SCAM_TEXT)
        assert vac is not None
        assert vac.status == "pending"
        assert vac.decided_by is None

    async def test_v20_t6_disabled_flag_previous_behavior(self, cfg,
                                                          sessions):
        """v2.0 T6: AUTO_TRUST_ENABLED=False — прежнее поведение: pending."""
        await seed_history(sessions, CH, 24, 1)
        assert cfg.auto_trust_enabled is False
        vac = await self._two_passes(cfg, sessions, VACANCY_TEXT)
        assert vac is not None
        assert vac.status == "pending"
        assert vac.decided_by is None


class TestAdminChannelsScreen:
    async def test_v20_t6_handshake_mark(self, env, sessions):
        """v2.0 T6: экран каналов — 🤝 у доверенного, у остальных нет."""
        env.ctx.cfg = replace(env.ctx.cfg, auto_trust_enabled=True)
        await seed_history(sessions, CH, 24, 1)
        async with sessions() as s:
            await repo.add_channel(s, CH)
            await repo.add_channel(s, "plain_jobs")
            await s.commit()
        await env.dp.feed_update(env.main_bot, upd(
            1, callback_query=cbq("adm:channels", ADMIN,
                                  message=msg("panel", ADMIN))))
        edits = [c for c in env.main_bot.session.calls
                 if isinstance(c, EditMessageText)]
        assert edits
        text = edits[-1].text
        assert "@trust_jobs" in text
        assert "@trust_jobs 🤝" in text
        assert "@plain_jobs" in text
        assert "@plain_jobs 🤝" not in text
