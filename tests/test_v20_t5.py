"""v2.0 T5: заметка о дневном лимите мгновенной доставки.

Условия (все проверяются в _deliver_instant_to_user после цикла):
лимит дня достигнут И остались ещё подходящие И kv-ключ
capnote:<uid>:<дата МСК> не выставлен — тогда ОДНО тихое сообщение с
кнопкой существующего callback_data (vac:0). cleanup_kv удаляет ключи
прошлых дней по префиксам search: и capnote:.
"""
from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram.methods import SendMessage

from app import repo
from app.distribution import _deliver_instant_to_user
from tests import tgmock
from tests.test_repo import make_pv

UID = 42
NOTICE_PREFIX = "📭 Сегодня вы получили"


def _today_msk() -> str:
    return datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d")


async def _mk_instant_candidate(sessions, uid=UID):
    """Кандидат с мгновенной доставкой и ролью python."""
    async with sessions() as s:
        await repo.upsert_user(s, uid, "cand")
        await repo.set_candidate(s, uid, display_name="C", title="Dev",
                                 about="x", roles=["python"],
                                 levels=["senior"], frequency="instant")
        await s.commit()
        return await repo.get_candidate(s, uid)


async def _mk_approved(sessions, n=2):
    """N одобренных python-вакансий (списком объектов)."""
    vacs = []
    async with sessions() as s:
        for i in range(1, n + 1):
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id=f"tg:t5/{i}"))
            await repo.decide_vacancy(s, v.id, True, 8111750343)
            await s.commit()
            vacs.append(await repo.get_vacancy(s, v.id))
    return vacs


def _notices(env):
    return [t for t in tgmock.sent_texts(env.main_bot)
            if t.startswith(NOTICE_PREFIX)]


class TestCapNotice:
    async def test_v20_t5_cap_reached_sends_once(self, env, sessions):
        """v2.0 T5: лимит достигнут (15/15), остались 2 подходящих — одно
        тихое сообщение с кнопкой vac:0; повторный тик в тот же день — 0."""
        cand = await _mk_instant_candidate(sessions)
        vacs = await _mk_approved(sessions, 2)

        sent = await _deliver_instant_to_user(env.ctx, cand, vacs, set(), 15)
        assert sent == 0
        notes = _notices(env)
        assert len(notes) == 1
        assert "15 вакансий" in notes[0]
        assert "Ещё подходящих: 2" in notes[0]
        # тихое (silent) и с существующим callback_data «Вакансии за неделю»
        note_calls = [c for c in env.main_bot.session.calls
                      if isinstance(c, SendMessage)
                      and (c.text or "").startswith(NOTICE_PREFIX)]
        assert note_calls[0].disable_notification is True
        assert note_calls[0].reply_markup is not None
        assert (note_calls[0].reply_markup.inline_keyboard[0][0].callback_data
                == "vac:0")
        # kv-ключ выставлен
        async with sessions() as s:
            assert await repo.kv_get(s, f"capnote:{UID}:{_today_msk()}") \
                is not None

        # повторный тик в тот же день — заметки больше нет
        sent2 = await _deliver_instant_to_user(env.ctx, cand, vacs, set(), 15)
        assert sent2 == 0
        assert len(_notices(env)) == 1

    async def test_v20_t5_below_cap_no_notice(self, env, sessions):
        """v2.0 T5: лимит не достигнут — карточки уходят, заметки нет."""
        cand = await _mk_instant_candidate(sessions)
        vacs = await _mk_approved(sessions, 2)

        sent = await _deliver_instant_to_user(env.ctx, cand, vacs, set(), 0)
        assert sent == 2
        assert _notices(env) == []

    async def test_v20_t5_cap_reached_no_remaining_no_notice(self, env,
                                                             sessions):
        """v2.0 T5: лимит достигнут, но всё подходящее уже отправлено —
        заметки нет, kv-ключ не создаётся."""
        cand = await _mk_instant_candidate(sessions)
        vacs = await _mk_approved(sessions, 2)
        already = {v.id for v in vacs}

        sent = await _deliver_instant_to_user(
            env.ctx, cand, vacs, already, 15)
        assert sent == 0
        assert _notices(env) == []
        async with sessions() as s:
            assert await repo.kv_get(s, f"capnote:{UID}:{_today_msk()}") \
                is None


class TestCleanupKv:
    async def test_v20_t5_cleanup_kv_drops_yesterday(self, sessions):
        """v2.0 T5: cleanup_kv удаляет вчерашние search:/capnote:, хранит
        сегодняшние и не трогает чужие ключи."""
        today = _today_msk()
        yesterday = "2026-06-14"
        async with sessions() as s:
            await repo.kv_set(s, f"search:7:{yesterday}", "5")
            await repo.kv_set(s, f"capnote:{UID}:{yesterday}", "1")
            await repo.kv_set(s, f"capnote:{UID}:{today}", "1")
            await repo.kv_set(s, "digest_last_day", today)
            await s.commit()
            removed = await repo.cleanup_kv(s)
            await s.commit()
        assert removed == 2
        async with sessions() as s:
            assert await repo.kv_get(s, f"search:7:{yesterday}") is None
            assert await repo.kv_get(s, f"capnote:{UID}:{yesterday}") is None
            assert await repo.kv_get(s, f"capnote:{UID}:{today}") == "1"
            assert await repo.kv_get(s, "digest_last_day") == today
