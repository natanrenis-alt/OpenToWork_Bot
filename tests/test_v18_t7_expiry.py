"""v1.8 T7: напоминание о продлении не теряется при временной ошибке.

Раньше kv_set(exp_warn:<id>) выполнялся ДО send_message: временная
ошибка (сеть, flood) навсегда гасила напоминание — автор не узнавал,
что вакансия вот-вот удалится. Теперь флаг ставится только после
успешной отправки; Forbidden тоже ставит флаг (повторять бесполезно)
и помечает автора blocked; остальные ошибки оставляют флаг пустым —
напоминание повторится на следующем суточном проходе.
"""
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage

from app import repo
from app.runner import _notify_expiring_vacancies
from tests.test_repo import make_pv

REC = 50


async def _mk_expiring(sessions):
    """Одобренная вакансия рекрутера, до TTL-удаления ≤ 3 дней."""
    async with sessions() as s:
        await repo.upsert_user(s, REC, f"u{REC}")
        await repo.set_recruiter(s, REC, display_name="HR", company="Acme",
                                 contact="@hr_acme")
        v = await repo.insert_parsed_vacancy(
            s, make_pv(external_id="tg:t7/1", title="Expiring Python Dev",
                       posted_days_ago=19),   # осталось 2 дня ≤ 3
            author_user_id=REC)
        await repo.decide_vacancy(s, v.id, True, 1)
        await s.commit()
        return v.id


def _raise_net(bot, method):
    raise TelegramNetworkError(method=method,
                               message="network is unreachable")


class TestExpiryFlagAfterSend:
    async def test_network_error_no_flag_then_retry(self, env, sessions):
        """Временная ошибка: флага нет, напоминание повторится."""
        vid = await _mk_expiring(sessions)
        env.ctx.bot.session.results[SendMessage] = _raise_net
        async with sessions() as s:
            await _notify_expiring_vacancies(env.ctx, s)
            assert await repo.kv_get(s, f"exp_warn:{vid}") is None
        # сеть починилась — следующий суточный проход доставляет напоминание
        del env.ctx.bot.session.results[SendMessage]
        async with sessions() as s:
            await _notify_expiring_vacancies(env.ctx, s)
            assert await repo.kv_get(s, f"exp_warn:{vid}") == "1"
        assert any("скоро удалится" in (c.text or "")
                   for c in env.ctx.bot.session.calls
                   if isinstance(c, SendMessage))

    async def test_success_sets_flag(self, env, sessions):
        vid = await _mk_expiring(sessions)
        async with sessions() as s:
            await _notify_expiring_vacancies(env.ctx, s)
            assert await repo.kv_get(s, f"exp_warn:{vid}") == "1"
        assert any("скоро удалится" in (c.text or "")
                   for c in env.ctx.bot.session.calls
                   if isinstance(c, SendMessage))

    async def test_forbidden_sets_flag_and_blocks(self, env, sessions):
        """Forbidden: доставить нельзя и повторять бессмысленно — флаг
        ставится, автор помечается blocked."""
        from tests.test_fanout import forbid_for

        vid = await _mk_expiring(sessions)
        env.ctx.bot.session.results[SendMessage] = forbid_for(REC)
        async with sessions() as s:
            await _notify_expiring_vacancies(env.ctx, s)
            assert await repo.kv_get(s, f"exp_warn:{vid}") == "1"
        async with sessions() as s:
            u = await repo.get_user(s, REC)
            assert u.blocked is True
