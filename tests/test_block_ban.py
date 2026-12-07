"""P0-4: разблокировка при активности, my_chat_member, настоящий бан."""
from app import repo
from app.handlers.candidate import CandW
from tests.conftest import feed, get_state, set_state
from tests import tgmock
from tests.tgmock import msg, upd

ADMIN = 8111750343


class TestBlockedLifecycle:
    async def test_upsert_resets_blocked(self, session):
        await repo.upsert_user(session, 42, "u42")
        await repo.mark_blocked(session, 42)
        assert (await repo.get_user(session, 42)).blocked is True
        # любой входящий апдейт = пользователь снова доступен
        await repo.upsert_user(session, 42, "u42")
        assert (await repo.get_user(session, 42)).blocked is False

    async def test_blocked_user_starts_and_gets_answer(self, env):
        # «мёртвый» пользователь разблокировал бота и пишет — бот отвечает
        async with env.sessions() as s:
            await repo.mark_blocked(s, 42)
            await s.commit()
        await feed(env, upd(1, message=msg("/start", 42)))
        assert tgmock.sent_texts(env.main_bot)  # молчания больше нет
        async with env.sessions() as s:
            assert (await repo.get_user(s, 42)).blocked is False

    async def test_my_chat_member_kicked_marks_blocked(self, env):
        await feed(env, tgmock.kicked_update(42))
        async with env.sessions() as s:
            assert (await repo.get_user(s, 42)).blocked is True

    async def test_my_chat_member_returned_unblocks(self, env):
        async with env.sessions() as s:
            await repo.mark_blocked(s, 42)
            await s.commit()
        await feed(env, tgmock.returned_update(42))
        async with env.sessions() as s:
            assert (await repo.get_user(s, 42)).blocked is False


class TestBan:
    async def test_ban_command_silences_user(self, env):
        await feed(env, upd(1, message=msg("/ban 42", ADMIN)))
        async with env.sessions() as s:
            assert (await repo.get_user(s, 42)).banned is True
        # забаненный пользователь не получает НИКАКИХ ответов
        n_before = len(tgmock.sent_texts(env.main_bot))
        await feed(env, upd(2, message=msg("/start", 42)))
        await feed(env, upd(3, message=msg("/vacancies", 42)))
        assert len(tgmock.sent_texts(env.main_bot)) == n_before
        assert await get_state(env, 42) is None

    async def test_unban_returns_functionality(self, env):
        await feed(env, upd(1, message=msg("/ban 42", ADMIN)))
        await feed(env, upd(2, message=msg("/unban 42", ADMIN)))
        await feed(env, upd(3, message=msg("/start", 42)))
        assert tgmock.sent_texts(env.main_bot)
        assert await get_state(env, 42) is None

    async def test_banned_user_hidden_from_search_and_broadcast(self, env, sessions):
        async with sessions() as s:
            await repo.set_candidate(s, 42, display_name="A",
                                     title="Python Dev", about="опыт",
                                     roles=["python"], levels=["middle"])
            await s.commit()
        await feed(env, upd(1, message=msg("/ban 42", ADMIN)))
        async with env.sessions() as s:
            assert await repo.search_candidates(s, ["python"]) == []
            assert 42 not in await repo.all_user_ids(s)
            assert await repo.candidates_for_instant(s) == []
            assert await repo.digest_due_candidates(s, "daily") == []

    async def test_cannot_ban_admin(self, env):
        await feed(env, upd(1, message=msg(f"/ban {ADMIN}", ADMIN)))
        async with env.sessions() as s:
            assert (await repo.get_user(s, ADMIN)).banned is False
        assert "нельзя" in "\n".join(tgmock.sent_texts(env.main_bot))

    async def test_non_admin_cannot_ban(self, env):
        async with env.sessions() as s:
            await repo.upsert_user(s, ADMIN, "boss")
            await repo.upsert_user(s, 100, "victim")
            await s.commit()
        await feed(env, upd(1, message=msg("/ban 100", 42)))  # не админ
        async with env.sessions() as s:
            assert (await repo.get_user(s, 100)).banned is False
            assert (await repo.get_user(s, ADMIN)).banned is False

    async def test_banned_user_keeps_wizard_state_isolated(self, env):
        """Бан не ломает других: состояние забаненного не влияет на мидлварь."""
        await set_state(env, 42, CandW.name)
        await feed(env, upd(1, message=msg("/ban 42", ADMIN)))
        await feed(env, upd(2, message=msg("Анна", 42)))  # забанен — глухо
        assert await get_state(env, 42) == CandW.name.state
        fsm = await set_state(env, 42, None)
        assert "name" not in await fsm.get_data()
