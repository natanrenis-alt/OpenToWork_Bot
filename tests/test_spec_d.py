"""БЛОК D (новое ТЗ): поиск кандидатов.

D1 — поиск без текста по фильтрам (sf:go); D2 — фильтр по стране;
D3 — строка активных фильтров над клавиатурой; D4 — сортировка по
updated_at DESC; D5 — дневной лимит просмотров анкет (антискрейп).
"""
from datetime import timedelta

from aiogram.methods import EditMessageText

from app import repo, texts
from app.models import utcnow
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd

ABOUT = ("Опыт 4 года: ведение партнёров, аналитика и отчётность. "
         "Работала с CRM и рекламой, готова к удалёнке.")


async def seed_candidates(sessions):
    """Три активных кандидата: разные страны/роли/свежесть обновлений."""
    async with sessions() as s:
        for uid, name, country, roles, delta_min in (
                (101, "Старый Петя", "Россия", ["python"], 300),
                (102, "Средняя Оля", "Сербия", ["python", "qa"], 100),
                (103, "Свежая Катя", "Россия", ["designer"], 0)):
            await repo.upsert_user(s, uid, f"u{uid}")
            c = await repo.set_candidate(
                s, uid, display_name=name, title=f"{name} Dev", about=ABOUT,
                country=country, roles=roles, levels=["middle"],
                frequency="daily")
            c.updated_at = utcnow() - timedelta(minutes=delta_min)
        await s.commit()


async def mk_recruiter(sessions, uid=42):
    async with sessions() as s:
        await repo.upsert_user(s, uid, f"u{uid}")
        await repo.set_recruiter(s, uid, display_name="R", contact="@r_hr")
        await s.commit()


def all_texts(env) -> list[str]:
    """Все тексты: новые сообщения + редактирования (safe_edit)."""
    texts_ = list(tgmock.sent_texts(env.main_bot))
    texts_.extend(e.text for e in tgmock.calls_of(env.main_bot, EditMessageText)
                  if e.text)
    return texts_


class TestSearchByFiltersOnly:
    async def test_go_button_runs_search_without_words(self, env, sessions):
        """D1: sf:go ищет только по фильтрам — без ключевых слов."""
        await seed_candidates(sessions)
        await mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/search", 42)))
        # фильтр по роли python
        await feed(env, upd(2, callback_query=cbq("sf:role", 42)))
        await feed(env, upd(3, callback_query=cbq("sfr:python", 42)))
        await feed(env, upd(4, callback_query=cbq("sf:go", 42)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any("Средняя Оля" in t for t in sent)     # python
        assert not any("Свежая Катя" in t for t in sent)  # дизайнер отфильтрован

    async def test_go_without_any_filters_shows_all(self, env, sessions):
        await seed_candidates(sessions)
        await mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/search", 42)))
        await feed(env, upd(2, callback_query=cbq("sf:go", 42)))
        sent = tgmock.sent_texts(env.main_bot)
        assert sum(1 for t in sent if "Dev" in t and "Найдено" not in t) >= 3


class TestCountryFilter:
    async def test_country_filter_flow(self, env, sessions):
        """D2: sf:country → ввод → поиск фильтрует по стране."""
        await seed_candidates(sessions)
        await mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/search", 42)))
        await feed(env, upd(2, callback_query=cbq("sf:country", 42)))
        from app.handlers.recruiter import Search
        assert await get_state(env, 42) == Search.country.state
        await feed(env, upd(3, message=msg("Россия", 42)))
        assert await get_state(env, 42) == Search.query.state
        # строка фильтров упоминает страну
        assert any("страна=Россия" in t for t in all_texts(env))
        await feed(env, upd(4, callback_query=cbq("sf:go", 42)))
        sent = tgmock.sent_texts(env.main_bot)
        assert any("Старый Петя" in t for t in sent)     # Россия
        assert not any("Средняя Оля" in t for t in sent)  # Сербия — мимо

    async def test_country_skip_removes_filter(self, env, sessions):
        await seed_candidates(sessions)
        await mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/search", 42)))
        await feed(env, upd(2, callback_query=cbq("sf:country", 42)))
        await feed(env, upd(3, message=msg("Сербия", 42)))
        await feed(env, upd(4, callback_query=cbq("sf:country", 42)))
        await feed(env, upd(5, message=msg("/skip", 42)))
        assert "страна=" not in all_texts(env)[-1]  # последний экран без страны

    async def test_reset_clears_country_too(self, env, sessions):
        await mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/search", 42)))
        await feed(env, upd(2, callback_query=cbq("sf:country", 42)))
        await feed(env, upd(3, message=msg("Россия", 42)))
        await feed(env, upd(4, callback_query=cbq("sf:photo", 42)))
        await feed(env, upd(5, callback_query=cbq("sf:reset", 42)))
        assert "страна=" not in all_texts(env)[-1]   # последний экран чист
        assert "только с фото" not in all_texts(env)[-1]


class TestFiltersLine:
    async def test_active_filters_shown_above_keyboard(self, env, sessions):
        """D3: активные фильтры видны текстом сообщения над клавиатурой."""
        await mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/search", 42)))
        assert any("Фильтры не заданы" in t for t in all_texts(env))
        await feed(env, upd(2, callback_query=cbq("sf:role", 42)))
        await feed(env, upd(3, callback_query=cbq("sfr:python", 42)))
        assert any("Фильтры: роль=Python Developer" in t for t in all_texts(env))
        await feed(env, upd(4, callback_query=cbq("sf:photo", 42)))
        assert any("только с фото" in t for t in all_texts(env))


class TestSearchOrdering:
    async def test_order_by_updated_at_desc(self, sessions):
        """D4: свежеобновлённые анкеты — выше в результатах."""
        from sqlalchemy import select

        from app.models import CandidateProfile
        async with sessions() as s:
            # seed_candidates: 101 старый, 102 средний, 103 свежий
            await seed_candidates(sessions)
            # перевставим через ту же сессию — seed уже закоммитил
        async with sessions() as s:
            found = await repo.search_candidates(s, [])
            assert [c.user_id for c in found] == [103, 102, 101]
            # и через SQL-текст тоже (не Python-сортировкой)
            q = (select(CandidateProfile.user_id)
                 .order_by(CandidateProfile.updated_at.desc()))
            assert [u for u in await s.scalars(q)][:3] == [103, 102, 101]


class TestSearchDailyLimit:
    async def _run_full_search(self, env):
        await feed(env, upd(1, message=msg("/search", 42)))
        await feed(env, upd(2, message=msg("Dev", 42)))

    async def test_counter_blocks_after_limit(self, env, sessions):
        """D5: сверх SEARCH_DAILY_LIMIT карточек в сутки — вежливый отказ."""
        await seed_candidates(sessions)
        await mk_recruiter(sessions)
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__,
                                   "search_daily_limit": 2,
                                   "search_page_size": 4})
        await self._run_full_search(env)
        # страница обрезана до остатка лимита (2 из 3)
        sent = tgmock.sent_texts(env.main_bot)
        shown_cards = [t for t in sent if "Dev" in t and "Найдено" not in t]
        assert len(shown_cards) == 2
        # вторая попытка — лимит исчерпан
        await feed(env, upd(3, message=msg("/search", 42)))
        await feed(env, upd(4, message=msg("Dev", 42)))
        assert any(texts.SEARCH_LIMIT_REACHED in t
                   for t in tgmock.sent_texts(env.main_bot))
        # счётчик в kv с московской датой
        from app.repo import search_counter_key
        async with env.sessions() as s:
            from app.repo import kv_get
            assert await kv_get(s, search_counter_key(42)) == "2"

    async def test_admin_without_limit(self, env, sessions):
        await seed_candidates(sessions)
        async with sessions() as s:
            await repo.upsert_user(s, 8111750343, "admin")
            await repo.set_recruiter(s, 8111750343, display_name="Admin",
                                     contact="@a_hr")
            await s.commit()
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__,
                                   "search_daily_limit": 1,
                                   "search_page_size": 4})
        await feed(env, upd(1, message=msg("/search", 8111750343)))
        await feed(env, upd(2, message=msg("Dev", 8111750343)))
        sent = tgmock.sent_texts(env.main_bot)
        shown = [t for t in sent if "Dev" in t and "Найдено" not in t]
        assert len(shown) == 3  # админ видит всех, лимит не режет

    async def test_favorites_counted_in_limit(self, env, sessions):
        """D5: избранное тоже учитывается в дневном лимите просмотров."""
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            await repo.set_recruiter(s, 42, display_name="R", contact="@r")
            for uid in (101, 102):
                await repo.upsert_user(s, uid, f"u{uid}")
                await repo.set_candidate(s, uid, display_name=f"C{uid}",
                                         title="Dev", about=ABOUT,
                                         roles=["python"])
                await repo.toggle_resume_like(s, 42, uid)
            await s.commit()
        cfg = env.ctx.cfg
        env.ctx.cfg = type(cfg)(**{**cfg.__dict__,
                                   "search_daily_limit": 1,
                                   "search_page_size": 4})
        await feed(env, upd(1, message=msg("/favorites", 42)))
        sent = tgmock.sent_texts(env.main_bot)
        shown = [t for t in sent if "C1" in t and "избранном" not in t]
        assert len(shown) == 1  # обрезано по лимиту
        # лимит исчерпан — поиск тоже откажет
        await feed(env, upd(2, message=msg("/search", 42)))
        await feed(env, upd(3, message=msg("Dev", 42)))
        assert any(texts.SEARCH_LIMIT_REACHED in t
                   for t in tgmock.sent_texts(env.main_bot))
