"""Блок E (v1.4): поиск кандидатов без загрузки текстов всех анкет.

search_candidates стал двухшаговым: лёгкий SELECT (user_id/roles/levels)
→ Python-фильтры роли/уровня → догрузка полных анкет найденных id кусками
по 500. Страна и «есть title или about» переехали в SQL. Результат и
сигнатура — те же.
"""
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.dialects import postgresql, sqlite

from app import repo
from app.models import CandidateProfile, User, utcnow

# ~30 анкет: разные роли/уровни/страны/фото/свежесть/видимость
SEED = [
    # (uid, roles, levels, country, title, about, photo, updated_мин_назад)
    (1, ["python"], ["senior"], "Serbia", "Python Dev", "long about", True, 10),
    (2, ["python"], ["middle"], "Serbia", "Python Dev", "long about", False, 20),
    (3, ["python"], ["junior"], "Russia", "Python Dev", "long about", True, 30),
    (4, ["python"], [], "Russia", "Python Dev", "long about", False, 40),
    (5, ["qa"], ["middle"], "Montenegro", "QA Engineer", "long about", True, 50),
    (6, ["qa"], ["senior"], "Montenegro", "QA Engineer", "long about", False, 60),
    (7, ["qa", "python"], ["middle"], "Serbia", "AQA", "long about", True, 70),
    (8, ["designer"], ["middle"], "Russia", "Designer", "long about", False, 80),
    (9, ["designer"], [], "", "Designer", "long about", True, 90),
    (10, ["affiliate"], ["senior"], "Georgia", "Media Buyer", "a" * 4000, False, 5),
    (11, ["affiliate"], ["middle"], "Georgia", "Media Buyer", "a" * 4000, True, 15),
    (12, ["hr"], ["senior"], "Russia", "HR", "about hr", False, 25),
    (13, ["hr"], ["lead"], "Serbia", "HR Lead", "about hr", True, 35),
    (14, ["python", "backend"], ["lead"], "Montenegro", "Team Lead", "x", False, 45),
    (15, ["frontend"], ["middle"], "Russia", "Frontend", "y", True, 55),
    (16, ["frontend"], ["junior"], "", "Frontend", "z", False, 65),
    (17, ["devops"], ["senior"], "Georgia", "DevOps", "d", True, 75),
    (18, ["devops"], ["middle"], "Serbia", "DevOps", "e", False, 85),
    (19, ["product"], ["lead"], "Russia", "Product", "p", True, 95),
    (20, ["product"], [], "Montenegro", "Product", "q", False, 105),
    (21, ["python"], ["senior"], "Georgia", "Django Dev", "django about", True, 2),
    (22, ["python"], ["middle"], "Georgia", "Django Dev", "django about", False, 12),
    (23, ["python"], ["junior"], "Serbia", "Flask Dev", "flask", True, 22),
    (24, ["python"], ["middle"], "", "FastAPI Dev", "fastapi", False, 32),
    (25, ["qa"], [], "Russia", "Manual QA", "m", True, 42),
    (26, ["designer"], ["senior"], "Montenegro", "Art Dir", "art", False, 52),
    (27, ["hr"], ["middle"], "Georgia", "IT Recruiter", "rec", True, 62),
    (28, ["affiliate"], ["junior"], "Russia", "Traffic Mgr", "t", False, 72),
    (29, ["devops"], ["lead"], "Montenegro", "SRE", "sre", True, 82),
    (30, ["product"], ["senior"], "Serbia", "PM", "pm", False, 92),
]


async def seed(sessions, *, hide=(33, 34), deactivate=35, block=36, ban=37):
    """30 видимых анкет + несколько невидимых (searchable/active/blocked/banned)."""
    async with sessions() as s:
        for uid, roles, levels, country, title, about, photo, delta in SEED:
            await repo.upsert_user(s, uid, f"u{uid}")
            c = await repo.set_candidate(
                s, uid, display_name=f"U{uid}", title=title, about=about,
                country=country, roles=roles, levels=levels, frequency="daily")
            if photo:
                c.photo_file_id = f"ph-{uid}"
            c.updated_at = utcnow() - timedelta(minutes=delta)
        # невидимые: скрытая, выключенная, blocked, banned — не в выдаче
        for uid in (33, 34, 35, 36, 37):
            await repo.upsert_user(s, uid, f"u{uid}")
            await repo.set_candidate(
                s, uid, display_name=f"U{uid}", title="Ghost Dev",
                about="hidden", roles=["python"], levels=["senior"],
                country="Serbia")
        await s.flush()
        for uid in hide:
            await repo.toggle_candidate_searchable(s, uid)
        await repo.toggle_candidate_active(s, deactivate)
        await repo.mark_blocked(s, block, True)
        await repo.set_banned(s, ban, True)
        await s.commit()


async def old_search(s, words, *, role="", level="", country="",
                     only_photo=False, limit=200):
    """Референс: прежняя реализация (полная ORM-выборка + Python-фильтры)."""
    q = (
        select(CandidateProfile)
        .join(User, User.id == CandidateProfile.user_id)
        .where(CandidateProfile.active.is_(True),
               CandidateProfile.searchable.is_(True),
               User.blocked.is_(False), User.banned.is_(False))
        .order_by(CandidateProfile.updated_at.desc())
    )
    if words:
        for w in words:
            esc = w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{esc}%"
            q = q.where(func.lower(CandidateProfile.title).like(like, escape="\\")
                        | func.lower(CandidateProfile.about).like(like, escape="\\")
                        | func.lower(func.coalesce(CandidateProfile.links, "")).like(
                            like, escape="\\"))
    if only_photo:
        q = q.where(or_(CandidateProfile.photo_file_id != "",
                        CandidateProfile.photo_blob.is_not(None)))
    rows = await s.scalars(q)
    out = []
    country_l = (country or "").strip().lower()
    for c in rows:
        if not (c.title or c.about):
            continue
        if country_l and country_l not in (c.country or "").lower():
            continue
        if role and role not in (c.roles or []):
            continue
        if level and level not in (c.levels or []):
            continue
        out.append(c)
        if len(out) >= limit:
            break
    return out


CASES = [
    dict(),                                                    # без фильтров
    dict(words=["django"]),                                    # слова
    dict(words=["python", "django"]),                          # два слова (AND)
    dict(role="python"),
    dict(role="qa", level="senior"),
    dict(country="Serbia"),
    dict(country="Georgia", role="python"),
    dict(only_photo=True),
    dict(words=["dev"], country="Serbia", only_photo=True),
    dict(level="lead"),
    dict(role="python", limit=3),
    dict(limit=5),
]


class TestSearchSameAsBefore:
    async def test_results_match_reference(self, sessions):
        await seed(sessions)
        async with sessions() as s:
            for case in CASES:
                kwargs = dict(case)
                words = kwargs.pop("words", [])
                new = await repo.search_candidates(s, words, **kwargs)
                ref = await old_search(s, words, **kwargs)
                assert [c.user_id for c in new] == [c.user_id for c in ref], (
                    kwargs or "no filters")
                # порядок сохранён: updated_at DESC
                stamps = [c.updated_at for c in new]
                assert stamps == sorted(stamps, reverse=True)

    async def test_limit_applied_after_filters(self, sessions):
        await seed(sessions)
        async with sessions() as s:
            full = await repo.search_candidates(s, ["dev"])
            assert len(full) > 5
            cut = await repo.search_candidates(s, ["dev"], limit=5)
            assert [c.user_id for c in cut] == [c.user_id for c in full][:5]

    async def test_invisible_profiles_excluded(self, sessions):
        await seed(sessions)
        async with sessions() as s:
            found = await repo.search_candidates(s, ["ghost"])
            assert found == []

    async def test_empty_title_and_about_skipped(self, sessions):
        async with sessions() as s:
            await repo.upsert_user(s, 90, "u90")
            await repo.set_candidate(s, 90, display_name="Пустая",
                                     roles=["python"], levels=["senior"])
            await s.commit()
        async with sessions() as s:
            found = await repo.search_candidates(s, [])
            assert 90 not in [c.user_id for c in found]


class TestFirstQueryLight:
    def test_first_step_does_not_select_about(self):
        """Первый шаг тянет только user_id/roles/levels — about (до 4000
        символов) не входит в SELECT ни под SQLite, ни под PostgreSQL."""
        from app.repo import _search_ids_stmt
        for dialect in (sqlite.dialect(), postgresql.dialect()):
            q = _search_ids_stmt(["python"], country="Serbia", only_photo=True)
            compiled = str(q.compile(dialect=dialect))
            cols = compiled.split("FROM")[0]
            assert "user_id" in cols and "roles" in cols and "levels" in cols
            assert "about" not in cols, compiled   # колонка не выбирается
            # предикаты по about (LIKE слов) — допустимы, выборка — нет

    def test_country_filter_in_sql(self):
        from app.repo import _search_ids_stmt
        q = _search_ids_stmt([], country="Serbia")
        compiled = str(q.compile(dialect=postgresql.dialect()))
        assert "candidate_profiles.country" in compiled

    async def test_second_step_loads_only_found(self, sessions):
        """Догрузка идёт кусками по 500 id только для прошедших фильтры."""
        await seed(sessions)
        async with sessions() as s:
            found = await repo.search_candidates(s, [], role="devops")
            assert {c.user_id for c in found} == {17, 18, 29}
