"""v1.9 T3: приватность — полное удаление анкеты и защита выдачи.

delete_candidate вычищает теперь и отклики, и репорты (раньше только
помечались resolved), и KV-флаги paid:*/rlike_notified:*; после
delete_ok FSM-состояние чистится. Выдача рекрутерам (карточка/CV/видео)
уходит с protect_content=True — свою карточку кандидат видит без
ограничений.
"""
from aiogram.methods import SendDocument, SendMessage, SendPhoto, SendVideo
from sqlalchemy import select

from app import repo
from app.distribution import send_candidate_card, send_cv
from app.models import KV, ResumeReport, VacancyApplication
from tests.conftest import feed, get_state, set_state
from tests.tgmock import cbq, upd
from tests.test_repo import make_pv

CAND, OTHER = 42, 43      # кандидат под удаление и «другой» кандидат
REC = 500                 # рекрутер-автор вакансии


async def _mk_candidate(sessions, uid=CAND, *, searchable=True):
    async with sessions() as s:
        await repo.upsert_user(s, uid, f"u{uid}")
        await repo.set_candidate(
            s, uid, display_name=f"Кто-то {uid}", title="Dev", about="x" * 60,
            roles=["python"], levels=["middle"], searchable=searchable)
        await s.commit()


async def _mk_vacancy(sessions) -> int:
    async with sessions() as s:
        await repo.upsert_user(s, REC, "hr")
        v = await repo.insert_parsed_vacancy(s, make_pv(), author_user_id=REC)
        await repo.decide_vacancy(s, v.id, True, 1)
        await s.commit()
        return v.id


class TestDeleteCandidateCleanup:
    async def test_traces_removed_others_intact(self, sessions):
        """Отклики/репорты/KV удалённого кандидата исчезают, чужие — целы."""
        await _mk_candidate(sessions, CAND)
        await _mk_candidate(sessions, OTHER)
        vid = await _mk_vacancy(sessions)
        async with sessions() as s:
            await repo.upsert_user(s, 90, "r90")
            await repo.upsert_user(s, 91, "r91")
            await repo.add_application(s, CAND, vid)
            await repo.add_application(s, OTHER, vid)
            await repo.add_resume_report(s, 90, CAND, "спам")
            await repo.add_resume_report(s, 91, OTHER, "спам")
            await repo.kv_set(s, f"paid:cv:{REC}:{CAND}", "01.01")
            await repo.kv_set(s, f"paid:vid:{REC}:{CAND}", "01.01")
            await repo.kv_set(s, f"rlike_notified:{REC}:{CAND}", "01.01")
            await repo.kv_set(s, f"paid:cv:{REC}:{OTHER}", "01.01")
            await repo.kv_set(s, f"rlike_notified:{REC}:{OTHER}", "01.01")
            await repo.kv_set(s, "paid:cv:500:99", "01.01")  # чужой cid
            await s.commit()

        async with sessions() as s:
            assert await repo.delete_candidate(s, CAND) is True
            await s.commit()

        async with sessions() as s:
            # отклики: только другого кандидата
            apps = (await s.scalars(select(VacancyApplication))).all()
            assert [(a.user_id, a.vacancy_id) for a in apps] == [(OTHER, vid)]
            # репорты: только на другого кандидата
            reps = (await s.scalars(select(ResumeReport))).all()
            assert [r.candidate_id for r in reps] == [OTHER]
            # KV: флаги удалённого кандидата ушли; чужие остались
            # (включая paid:…:99 — cid не совпадает, LIKE не цепляет)
            keys = {k for (k,) in await s.execute(select(KV.key))}
            assert not any(k.endswith(f":{CAND}") and k.startswith(("paid:", "rlike_notified:"))
                           for k in keys)
            assert {f"paid:cv:{REC}:{OTHER}", f"rlike_notified:{REC}:{OTHER}",
                    "paid:cv:500:99"} <= keys
            # профиль удалён, другой кандидат жив
            assert await repo.get_candidate(s, CAND) is None
            assert await repo.get_candidate(s, OTHER) is not None

    async def test_no_candidate_returns_false(self, sessions):
        async with sessions() as s:
            assert await repo.delete_candidate(s, CAND) is False


class TestDeleteOkClearsState:
    async def test_state_cleared_after_delete_ok(self, env, sessions):
        await _mk_candidate(env.sessions)
        # пользователь завис в визарде (например, начал перезаполнение)
        from app.handlers.candidate import CandW

        await set_state(env, CAND, CandW.title, {"name": "x"})
        await feed(env, upd(1, callback_query=cbq("pe:c:delete", CAND)))
        await feed(env, upd(2, callback_query=cbq("pe:c:delete_ok", CAND)))
        assert await get_state(env, CAND) is None


def _photo_calls(env):
    return [c for c in env.main_bot.session.calls if isinstance(c, SendPhoto)]


def _video_calls(env):
    return [c for c in env.main_bot.session.calls if isinstance(c, SendVideo)]


def _msg_calls(env):
    return [c for c in env.main_bot.session.calls if isinstance(c, SendMessage)]


async def _mk_candidate_with_media(sessions, uid=CAND):
    await _mk_candidate(sessions, uid)
    async with sessions() as s:
        c = await repo.get_candidate(s, uid)
        c.photo_file_id = "ph-file"
        c.video_file_id = "vid-file"
        c.cv_file_id = "doc-file"
        c.cv_file_name = "cv.pdf"
        await s.commit()


class TestProtectContent:
    async def test_photo_card_recruiter_protected(self, env, sessions):
        """Карточка с фото рекрутеру — protect_content=True."""
        await _mk_candidate_with_media(sessions)
        async with sessions() as s:
            c = await repo.get_candidate(s, CAND)
            await send_candidate_card(env.main_bot, s, 500, c, 500)
        calls = _photo_calls(env)
        assert calls and all(c.protect_content is True for c in calls)

    async def test_photo_card_self_view_not_protected(self, env, sessions):
        """Свою карточку кандидат видит без защиты."""
        await _mk_candidate_with_media(sessions)
        async with sessions() as s:
            c = await repo.get_candidate(s, CAND)
            await send_candidate_card(env.main_bot, s, CAND, c, CAND,
                                      self_view=True)
        calls = _photo_calls(env)
        assert calls and all(c.protect_content is False for c in calls)

    async def test_text_card_recruiter_protected(self, env, sessions):
        """Карточка без медиа (текст) рекрутеру — protect_content=True."""
        await _mk_candidate(sessions)
        async with sessions() as s:
            c = await repo.get_candidate(s, CAND)
            await send_candidate_card(env.main_bot, s, 500, c, 500)
        calls = _msg_calls(env)
        assert calls and all(c.protect_content is True for c in calls)

    async def test_video_card_protected(self, env, sessions):
        """Карточка с видео (без фото) рекрутеру — protect_content=True."""
        await _mk_candidate_with_media(sessions)
        async with sessions() as s:
            c = await repo.get_candidate(s, CAND)
            c.photo_file_id = ""
            await s.commit()
            await send_candidate_card(env.main_bot, s, 500, c, 500)
        calls = _video_calls(env)
        assert calls and all(c.protect_content is True for c in calls)

    async def test_send_cv_default_protected(self, env, sessions):
        """CV по умолчанию уходит с запретом пересылки."""
        await _mk_candidate_with_media(sessions)
        async with sessions() as s:
            c = await repo.get_candidate(s, CAND)
            await send_cv(env.main_bot, s, 500, c)
        calls = [c for c in env.main_bot.session.calls
                 if isinstance(c, SendDocument)]
        assert calls and all(c.protect_content is True for c in calls)

    async def test_send_cv_unprotected_on_demand(self, env, sessions):
        """Явный protect=False снимает защиту (для особых случаев)."""
        await _mk_candidate_with_media(sessions)
        async with sessions() as s:
            c = await repo.get_candidate(s, CAND)
            await send_cv(env.main_bot, s, CAND, c, protect=False)
        calls = [c for c in env.main_bot.session.calls
                 if isinstance(c, SendDocument)]
        assert calls and all(c.protect_content is False for c in calls)
