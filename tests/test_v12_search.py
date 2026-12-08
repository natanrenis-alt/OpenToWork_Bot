"""v1.2 (блок H): приватность выдачи поиска.

Страницы выдачи берут анкеты по id из FSM — между запросом и следующей
страницей кандидат мог скрыться (searchable=0), выключить анкету или
заблокировать бота. Перед показом каждой страницы видимость
перепроверяется: скрытые анкеты не показываются, не списывают дневной
бюджет и не ломают пагинацию (нет зацикливания страницы на скрытом
хвосте и повторных карточек).
"""
from __future__ import annotations

import re

from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import SendMessage

from app import repo
from app.handlers.recruiter import Search
from tests import tgmock
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd


async def _mk_recruiter(s, uid: int = 42):
    await repo.upsert_user(s, uid, f"rec{uid}", "Рекрутер")
    await repo.set_verified(s, uid)
    await repo.set_recruiter(s, uid, display_name=f"R{uid}",
                             contact=f"@rec{uid}", active=True)


async def _mk_candidate(s, uid: int):
    await repo.upsert_user(s, uid, f"cand{uid}", "Кандидат")
    await repo.set_verified(s, uid)
    await repo.set_candidate(
        s, uid, display_name=f"C{uid}", title="Python Dev", about="опыт",
        roles=["python"], levels=["senior"])


async def _points(sessions, uid: int = 42) -> int:
    async with sessions() as s:
        return await repo.search_shown_today(s, uid)


async def _hide(sessions, uid: int) -> None:
    async with sessions() as s:
        c = await repo.get_candidate(s, uid)
        c.searchable = False
        await s.commit()


def _page_size(env, n: int) -> None:
    """SEARCH_PAGE_SIZE на время теста (cfg — frozen dataclass)."""
    object.__setattr__(env.ctx.cfg, "search_page_size", n)


def _shown_cards(env) -> list[int]:
    """Порядок показанных карточек кандидатов (по имени в подписи)."""
    joined = "\n".join(m.text or ""
                       for m in tgmock.calls_of(env.main_bot, SendMessage))
    return [int(x) for x in re.findall(r"\bC(\d+) —", joined)]


async def _mk_batch(s, uids: tuple[int, ...]) -> None:
    """Рекрутер + кандидаты; updated_at расставлены вручную, чтобы выдача
    (сортировка по свежести) была ровно uids в этом порядке."""
    from datetime import datetime, timedelta

    await _mk_recruiter(s)
    base = datetime(2026, 1, 1, 12, 0)
    for i, uid in enumerate(uids):
        await _mk_candidate(s, uid)
        c = await repo.get_candidate(s, uid)
        c.updated_at = base + timedelta(minutes=len(uids) - 1 - i)


class TestSearchPagesVisibility:
    async def _start(self, env, sessions, uids: tuple[int, ...]) -> None:
        """Рекрутер 42 ищет «python»; выдача — ровно uids в этом порядке."""
        async with sessions() as s:
            await _mk_batch(s, uids)
            await s.commit()
        await feed(env, upd(1, message=msg("/search", 42)))
        assert await get_state(env, 42) == Search.query.state
        await feed(env, upd(2, message=msg("python", 42)))

    async def test_page2_rechecks_searchable(self, env, sessions):
        """Скрытие анкеты между страницами: следующая страница её не показывает
        и дневной бюджет за неё не списывается."""
        _page_size(env, 2)
        await self._start(env, sessions, (77, 78, 79, 80))
        assert _shown_cards(env) == [77, 78]  # страница 1
        await _hide(sessions, 79)
        await feed(env, upd(3, callback_query=cbq("spg:2", 42)))
        assert _shown_cards(env) == [77, 78, 80]  # 79 скрылся — пропущен
        assert await _points(sessions) == 3  # скрытая анкета очков не стоит

    async def test_hidden_tail_no_stall_no_duplicates(self, env, sessions):
        """Скрытый в конце окна кандидат не зацикливает страницу и не
        дублирует карточки: офсет уходит на всё окно, выдача завершается."""
        _page_size(env, 2)
        await self._start(env, sessions, (77, 78, 79, 80))
        await _hide(sessions, 80)  # последний id второго окна
        await feed(env, upd(3, callback_query=cbq("spg:2", 42)))
        assert _shown_cards(env) == [77, 78, 79]
        assert "это всё" in "\n".join(tgmock.sent_texts(env.main_bot))
        assert await _points(sessions) == 3

    async def test_blocked_user_not_rendered(self, env, sessions):
        """Анкета заблокированного пользователя не показывается на странице."""
        _page_size(env, 2)
        await self._start(env, sessions, (77, 78, 79, 80))
        async with sessions() as s:
            await repo.mark_blocked(s, 79, True)
            await s.commit()
        await feed(env, upd(3, callback_query=cbq("spg:2", 42)))
        assert _shown_cards(env) == [77, 78, 80]

    async def test_deactivated_candidate_not_rendered(self, env, sessions):
        """Выключенная анкета (active=0) пропускается на следующей странице."""
        _page_size(env, 2)
        await self._start(env, sessions, (77, 78, 79, 80))
        async with sessions() as s:
            c = await repo.get_candidate(s, 79)
            c.active = False
            await s.commit()
        await feed(env, upd(3, callback_query=cbq("spg:2", 42)))
        assert _shown_cards(env) == [77, 78, 80]

    async def test_daily_limit_truncation_still_continues(self, env, sessions):
        """B9 не сломан: страница, обрезанная дневным лимитом, не съедает
        остаток выдачи — после сброса счётчика «Дальше» продолжает с того же id."""
        _page_size(env, 4)
        async with sessions() as s:
            await _mk_batch(s, (77, 78, 79, 80))
            await repo.bump_search_counter(s, 42, 148)
            await s.commit()
        await feed(env, upd(1, message=msg("/search", 42)))
        await feed(env, upd(2, message=msg("python", 42)))
        assert _shown_cards(env) == [77, 78]  # осталось 2 очка — окно обрезано
        assert "это всё" not in "\n".join(tgmock.sent_texts(env.main_bot))
        async with sessions() as s:  # «на следующий день»: счётчик обнулился
            await repo.kv_del(s, repo.search_counter_key(42))
            await s.commit()
        await feed(env, upd(3, callback_query=cbq("spg:2", 42)))
        assert _shown_cards(env) == [77, 78, 79, 80]

    async def test_fsm_ids_not_mutated(self, env, sessions):
        """Список result_ids в FSM не мутирует — страницы читают исходную выдачу."""
        _page_size(env, 2)
        await self._start(env, sessions, (77, 78, 79, 80))
        await _hide(sessions, 79)
        await feed(env, upd(3, callback_query=cbq("spg:2", 42)))
        key = StorageKey(chat_id=42, user_id=42, bot_id=env.main_bot.id)
        data = await env.dp.storage.get_data(key)
        assert data["result_ids"] == [77, 78, 79, 80]
        assert data["offset"] == 4


class TestVisibleCandidatesRepo:
    async def test_preserves_order_and_filters(self, sessions):
        """visible_candidates: видимые в порядке переданного списка, скрытые
        и несуществующие id отбрасываются."""
        async with sessions() as s:
            for uid in (77, 78, 79):
                await _mk_candidate(s, uid)
            c = await repo.get_candidate(s, 78)
            c.searchable = False
            await s.commit()
            got = await repo.visible_candidates(s, [79, 78, 77, 999])
        assert [c.user_id for c in got] == [79, 77]

    async def test_empty_ids(self, sessions):
        async with sessions() as s:
            assert await repo.visible_candidates(s, []) == []
