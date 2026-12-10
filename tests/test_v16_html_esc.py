"""v1.6 hotfix: HTML-экранирование пользовательского ввода при parse_mode=HTML.

Пользовательский текст с «<», «>», «&» ломал разметку (Telegram:
«can't parse entities» — сообщение не доставалось вовсе). Проверяем три
места, где ввод попадает в HTML-сообщение без экранирования:
  1. профиль рекрутера (/profile): имя, компания, контакт;
  2. уведомление о сроке вакансии (worker): название вакансии;
  3. алерт админу о канале: имя канала и текст последней ошибки.
"""
from aiogram.methods import SendMessage

from app import repo
from app.runner import _alert_disabled_channels, _notify_expiring_vacancies
from tests import tgmock
from tests.conftest import feed
from tests.test_repo import make_pv
from tests.tgmock import msg, upd


async def _mk_recruiter(s, uid: int) -> None:
    await repo.upsert_user(s, uid, f"rec{uid}")
    await repo.set_verified(s, uid)


class TestRecruiterProfileEscape:
    async def test_html_in_profile_fields_escaped(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            await repo.set_recruiter(
                s, 50, display_name="Анна <hr>", company="ООО <Ромашка>",
                contact="@anna <bot>")
            await s.commit()
        await feed(env, upd(1, message=msg("/profile", 50)))
        texts_ = tgmock.sent_texts(env.main_bot)
        prof = next(t for t in texts_ if "Ваш профиль рекрутера" in t)
        assert "Анна &lt;hr&gt;" in prof
        assert "ООО &lt;Ромашка&gt;" in prof
        assert "Контакт: @anna &lt;bot&gt;" in prof
        # «сырые» фрагменты не должны просачиваться в разметку
        assert "<hr>" not in prof and "<Ромашка>" not in prof

    async def test_plain_values_unchanged(self, env, sessions):
        """Обычные значения (кавычки-ёлочки, @) выглядят как раньше."""
        async with sessions() as s:
            await _mk_recruiter(s, 51)
            await repo.set_recruiter(
                s, 51, display_name="Анна «Нюша»",
                company="Яндекс.Практикум", contact="@anna_nyusha")
            await s.commit()
        await feed(env, upd(1, message=msg("/profile", 51)))
        texts_ = tgmock.sent_texts(env.main_bot)
        prof = next(t for t in texts_ if "Ваш профиль рекрутера" in t)
        assert "Анна «Нюша» · Яндекс.Практикум" in prof
        assert "Контакт: @anna_nyusha" in prof


class TestExpiringNotifyEscape:
    async def test_vacancy_title_escaped(self, env, sessions):
        async with sessions() as s:
            await _mk_recruiter(s, 50)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id="tg:esc/1",
                           title="Python <backend> dev",
                           posted_days_ago=19),  # осталось 2 дня ≤ 3
                author_user_id=50)
            await repo.decide_vacancy(s, v.id, True, 1)
            await s.commit()
        async with sessions() as s:
            await _notify_expiring_vacancies(env.ctx, s)
        notes = [t for t in tgmock.sent_texts(env.main_bot)
                 if "скоро удалится" in t]
        assert len(notes) == 1
        assert "&lt;backend&gt;" in notes[0]
        assert "<backend>" not in notes[0]


class TestChannelAlertEscape:
    async def test_name_and_error_escaped(self, env, sessions):
        async with sessions() as s:
            ch = await repo.add_channel(s, "chan<bad>")
            ch.enabled = False
            ch.fail_count = 96  # отключён воркером по здоровью, не вручную
            ch.last_error = "<b>boom</b> & fail"
            await s.commit()
        async with sessions() as s:
            await _alert_disabled_channels(env.ctx, s)
        alerts = [c.text for c in tgmock.calls_of(env.admin_bot, SendMessage)]
        assert any(
            "chan&lt;bad&gt;" in t
            and "&lt;b&gt;boom&lt;/b&gt; &amp; fail" in t
            for t in alerts)
