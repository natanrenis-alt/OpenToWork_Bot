"""v2.2 T9: воронка в админ-статистике.

repo.admin_stats получает ключ funnel: когорта пользователей с
created_at за последние 7 дней — started → verified → role_chosen →
cand_ready (роли или want_all) → got_vacancy (sent_vacancies) →
engaged (лайк вакансии или отклик) → returned (last_seen ≥ created_at
+ сутки). Агрегирующие запросы, по одному на метрику. render_stats
выводит блок «📊 Воронка (7 дней)» только в полном режиме (short=True
— без воронки); started == 0 — «нет данных».
"""
from datetime import timedelta

from app import repo
from app.handlers.admin import render_stats
from app.models import utcnow
from tests.test_repo import make_pv


async def _mk_user(s, uid: int, *, created_days_ago: float = 0,
                   verified: bool = False, returned_after_1d: bool = False):
    """Юзер когорты: last_seen по умолчанию — сразу после создания
    (не «вернулся»); returned_after_1d — заходил на сутки позже."""
    u = await repo.upsert_user(s, uid, f"u{uid}")
    u.created_at = utcnow() - timedelta(days=created_days_ago)
    if returned_after_1d:
        u.last_seen = u.created_at + timedelta(days=1, hours=1)
    else:
        u.last_seen = u.created_at + timedelta(minutes=5)
    if verified:
        u.verified_at = utcnow()
    return u


class TestFunnelRepo:
    async def test_funnel_counts_stages(self, session):
        """Пользователи в разных стадиях дают правильные метрики."""
        # 1) «стартовал и пропал»: только юзер, без верификации
        await _mk_user(session, 101, created_days_ago=1)
        # 2) верифицирован, но роль не выбрал
        await _mk_user(session, 102, created_days_ago=2, verified=True)
        # 3) выбрал роль рекрутера, кандидата нет
        await _mk_user(session, 103, created_days_ago=1, verified=True)
        await repo.set_recruiter(session, 103, display_name="R",
                                 company="C", contact="@r")
        # 4) кандидат с ролями (готов), получил вакансию, лайкнул
        await _mk_user(session, 104, created_days_ago=3, verified=True,
                       returned_after_1d=True)
        await repo.set_candidate(session, 104, display_name="Cand",
                                 roles=["python"], levels=["middle"],
                                 frequency="instant")
        # 5) кандидат только want_all (быстрый старт без ролей)
        await _mk_user(session, 105, created_days_ago=1)
        await repo.set_candidate(session, 105, display_name="W",
                                 want_all=True, frequency="daily")
        # 6) кандидат БЕЗ ролей и без want_all (быстрый старт брошен)
        await _mk_user(session, 106, created_days_ago=1)
        await repo.set_candidate(session, 106, display_name="E",
                                 frequency="daily")
        # 7) старый пользователь (вне когорты 7 дней) — не считается
        await _mk_user(session, 107, created_days_ago=10, verified=True)
        await repo.set_candidate(session, 107, display_name="Old",
                                 roles=["qa"], frequency="daily")
        # вакансия, доставка, лайк для 104
        v = await repo.insert_parsed_vacancy(session, make_pv())
        await repo.add_sent(session, 104, v.id, "instant")
        await repo.toggle_vacancy_like(session, 104, v.id)
        await session.commit()

        stats = await repo.admin_stats(session)
        f = stats["funnel"]
        assert f["started"] == 6           # 101-106 (107 вне когорты)
        assert f["verified"] == 3          # 102, 103, 104 (107 вне когорты)
        assert f["role_chosen"] == 4       # 103-106; 101/102 без профилей
        assert f["cand_ready"] == 2        # 104 (роли) и 105 (want_all)
        assert f["got_vacancy"] == 1       # 104
        assert f["engaged"] == 1           # 104 (лайк)
        assert f["returned"] == 1          # 104 (last_seen > created+1д)

    async def test_engaged_counts_applications_too(self, session):
        """Отклик на вакансию — тоже вовлечённость."""
        await _mk_user(session, 201, created_days_ago=1)
        v = await repo.insert_parsed_vacancy(
            session, make_pv(external_id="tg:f/1"))
        v.author_user_id = 999
        from app.models import VacancyApplication
        session.add(VacancyApplication(user_id=201, vacancy_id=v.id))
        await session.commit()
        stats = await repo.admin_stats(session)
        assert stats["funnel"]["engaged"] == 1

    async def test_empty_cohort(self, session):
        """Когорта пуста — все нули (рендер скажет «нет данных»)."""
        stats = await repo.admin_stats(session)
        assert stats["funnel"]["started"] == 0
        assert stats["funnel"]["verified"] == 0


class TestFunnelRender:
    def _full_stats(self, **funnel):
        base = {
            "users": 1, "users_new_24h": 1, "users_new_7d": 1,
            "verified": 1, "blocked": 0, "banned": 0,
            "candidates": 1, "candidates_off": 0, "candidates_hidden": 0,
            "recruiters": 0, "recruiters_off": 0,
            "vac_approved": 1, "vac_pending": 0, "vac_rejected": 0,
            "vac_likes": 0, "likes_24h": 0, "resume_likes": 0,
            "reports": 0, "channels": 1, "sent_24h": 0,
            "sent_by_via": {},
            "funnel": {
                "started": 10, "verified": 8, "role_chosen": 6,
                "cand_ready": 5, "got_vacancy": 4, "engaged": 2,
                "returned": 3,
            },
        }
        base["funnel"].update(funnel)
        return base

    def test_full_mode_renders_funnel(self):
        text = render_stats(self._full_stats(), short=False)
        assert "📊 Воронка (7 дней):" in text
        assert "старт: 10 (100% от старта)" in text
        assert "верифицированы: 8 (80% от старта)" in text
        assert "выбрали роль: 6 (60% от старта)" in text
        assert "анкета кандидата готова: 5 (50% от старта)" in text
        assert "получили вакансию: 4 (40% от старта)" in text
        assert "лайкнули/откликнулись: 2 (20% от старта)" in text
        assert "вернулись на 2-й день+: 3 (30% от старта)" in text

    def test_short_mode_has_no_funnel(self):
        text = render_stats(self._full_stats(), short=True)
        assert "Воронка" not in text

    def test_zero_started_shows_no_data(self):
        text = render_stats(self._full_stats(started=0), short=False)
        assert "📊 Воронка (7 дней): нет данных" in text
        assert "% от старта" not in text

    def test_rounding_of_percent(self):
        text = render_stats(self._full_stats(started=3, verified=1),
                            short=False)
        # 1/3 → 33%
        assert "верифицированы: 1 (33% от старта)" in text

    def test_missing_funnel_key_ok(self):
        """Старый вызов без funnel — блок просто не выводится."""
        stats = self._full_stats()
        del stats["funnel"]
        text = render_stats(stats, short=False)
        assert "Воронка" not in text

    async def test_render_of_real_stats(self, session):
        """Полный цикл: admin_stats → render_stats (не падает на живых данных)."""
        await _mk_user(session, 301, created_days_ago=1, verified=True)
        await repo.set_candidate(session, 301, display_name="X",
                                 roles=["python"], frequency="daily")
        await session.commit()
        stats = await repo.admin_stats(session)
        text = render_stats(stats, short=False)
        assert "📊 Воронка (7 дней):" in text
        assert "старт: 1 (100% от старта)" in text
