"""v1.7 T1: гейт подписки в instant-доставке проверяется лениво.

Раньше instant_delivery_tick на каждом тике (раз в минуту) вызывал
gate_denies для КАЖДОГО кандидата с frequency=instant — даже если ему
нечего слать: при росте базы это тысячи getChatMember в минуту и упор в
лимиты Telegram. Теперь проверка переехала в _deliver_instant_to_user и
выполняется только когда у пользователя реально есть карточки к доставке
(подходящие есть, ещё не отправлены, лимиты не съедены). Семантика F2 не
изменилась: gate=False → карточек нет; gate=None/ошибка → fail-open.
"""
from sqlalchemy import select

from app import repo
from app.distribution import instant_delivery_tick
from app.models import SentVacancy
from tests import tgmock
from tests.test_v16_f2_gate_delivery import (
    StubGate, _approved_vacancy, _fast_ctx, _mk_instant_candidate,
)
from tests.test_repo import make_pv


async def _mk_other_role_vacancy(s, ext: str) -> int:
    """Одобренная вакансия, НЕ подходящая тестовому кандидату (roles)."""
    v = await repo.insert_parsed_vacancy(
        s, make_pv(external_id=ext, title="Дизайнер интерфейсов"))
    v.roles = ["designer"]
    await repo.decide_vacancy(s, v.id, True, 1)
    await s.commit()
    return v.id


class TestGateIsLazy:
    async def test_candidate_without_matching_vacancies_no_gate_calls(self, env):
        """Кандидат есть, подходящих вакансий нет — гейт не дёргается."""
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_instant_candidate(s, 42)
            await _mk_other_role_vacancy(s, "tg:t1/other")
        gate = StubGate(result=False)
        ctx.gate = gate
        sent = await instant_delivery_tick(ctx)
        assert sent == 0
        assert gate.calls == []

    async def test_all_matched_already_sent_no_gate_calls(self, env):
        """Всё подходящее уже отправлено — гейт не дёргается."""
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_instant_candidate(s, 42)
            vid = await _approved_vacancy(s, "tg:t1/sent")
            await repo.add_sent(s, 42, vid, "instant")
            await s.commit()
        gate = StubGate(result=False)
        ctx.gate = gate
        sent = await instant_delivery_tick(ctx)
        assert sent == 0
        assert gate.calls == []

    async def test_unsubscribed_with_todo_exactly_one_gate_call(self, env):
        """Есть что слать, но пользователь отписался: карточек нет, строки
        sent_vacancies нет, гейт вызван ровно один раз."""
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_instant_candidate(s, 42)
            await _approved_vacancy(s, "tg:t1/fresh")
        gate = StubGate(result=False)
        ctx.gate = gate
        sent = await instant_delivery_tick(ctx)
        assert sent == 0
        assert tgmock.sent_texts(ctx.bot) == []
        assert gate.calls == [42]  # ровно один вызов — не по кнопке на карточку
        async with ctx.sessions() as s:
            rows = (await s.scalars(select(SentVacancy))).all()
            assert rows == []

    async def test_subscribed_with_todo_delivered_one_gate_call(self, env):
        """Есть что слать и пользователь подписан: доставка идёт, гейт
        вызван ровно один раз."""
        ctx = _fast_ctx(env)
        async with ctx.sessions() as s:
            await _mk_instant_candidate(s, 42)
            await _approved_vacancy(s, "tg:t1/go")
        gate = StubGate(result=True)
        ctx.gate = gate
        sent = await instant_delivery_tick(ctx)
        assert sent == 1
        assert any("Python" in t for t in tgmock.sent_texts(ctx.bot))
        assert gate.calls == [42]
        async with ctx.sessions() as s:
            rows = (await s.scalars(select(SentVacancy))).all()
            assert len(rows) == 1 and rows[0].via == "instant"
