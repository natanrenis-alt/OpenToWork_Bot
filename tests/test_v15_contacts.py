"""v1.5: боты и каналы не становятся «рекрутерами» в карточке.

Футер «@some_channel» или «@xxx_bot» раньше проходил как личный контакт
(kind=username): юзернеймы ботов не фильтровались вовсе, а блок-лист знал
только включённые каналы из таблицы channels. Теперь имена на «bot»
отсекаются (все TG-боты обязаны заканчиваться на «bot»), имена,
раскрытые в том же тексте как каналы (t.me/s/<name>, t.me/<name>/<id>),
тоже; блок-лист воркера — по всем каналам таблицы, включая выключенные.
"""
from __future__ import annotations

from app import repo
from app.models import utcnow
from app.textparse import collect_contacts, parse_vacancy_text

VACANCY_BODY = (
    "Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 лет, Django, "
    "PostgreSQL. Обязанности: разработка сервиса. Отклик: {contact}")


class TestBotUsernames:
    def test_bot_mention_not_personal_contact(self):
        contacts = collect_contacts(
            "Вакансия дня! Писать @hr_helper_bot")
        assert not [c for c in contacts if c.is_personal]

    def test_bot_tme_link_not_personal_contact(self):
        contacts = collect_contacts(
            "Вакансия дня! Писать https://t.me/hr_helper_bot")
        assert not [c for c in contacts if c.is_personal]

    def test_vacancy_with_only_bot_contact_has_no_direct(self):
        pv = parse_vacancy_text(
            "Требуется менеджер. Опыт от года. Писать @apply_fast_bot")
        assert not pv.has_direct_contact

    def test_human_recruiter_still_personal(self):
        contacts = collect_contacts("Вакансия! Писать @hr_real_guy")
        assert [c.value for c in contacts if c.is_personal] == ["hr_real_guy"]


class TestChannelRevealedNames:
    def test_tme_s_link_reveals_footer_mention(self):
        """Пост со ссылкой-превью канала t.me/s/<name> и футером «@<name>»:
        упоминание — подпись канала, не личный контакт рекрутера."""
        contacts = collect_contacts(
            "Источник: https://t.me/s/promo_channel\n"
            "Вакансия! Писать @promo_channel")
        assert not [c for c in contacts if c.is_personal]

    def test_post_link_reveals_channel_mention(self):
        """t.me/<name>/<id> — пост в канале: имя <name> раскрыто как
        канал, его @упоминание в том же тексте — не рекрутер."""
        contacts = collect_contacts(
            "Оригинал: https://t.me/some_channel/777\n"
            "Вакансия! Писать @some_channel")
        personal = [c.value for c in contacts if c.is_personal]
        assert "some_channel" not in personal
        # сама ссылка на пост остаётся фолбэком «Канал рекрутера»
        channels = [c.value for c in contacts if c.kind == "channel"]
        assert channels == ["some_channel/777"]

    def test_channel_post_link_alone_is_channel_fallback(self):
        contacts = collect_contacts(
            "Вакансия! Смотреть https://t.me/other_ch/42")
        assert [c.kind for c in contacts] == ["channel"]
        assert contacts[0].value == "other_ch/42"

    def test_recruiter_next_to_channel_link_survives(self):
        """Рядом с раскрытым каналом живой рекрутер остаётся контактом."""
        contacts = collect_contacts(
            "Источник: https://t.me/s/promo_channel\n"
            "Вакансия! Писать @hr_real_guy")
        assert [c.value for c in contacts if c.is_personal] == ["hr_real_guy"]


class TestWorkerBlocklist:
    async def test_disabled_channel_footer_not_recruiter(self, cfg, sessions):
        """Футер «@<выключенный канал>» не становится контактом рекрутера:
        блок-лист воркера — по всем каналам таблицы, не только включённым
        (v1.5). Раньше подпись на отключённый канал проходила в карточку."""
        from worker.main import Worker

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                if name != "live_jobs":
                    return []
                return [{
                    "id": 10,
                    "created_at": utcnow().isoformat()[:19],
                    "text": ("Middle QA Engineer\nУдалённо.\nТестирование. "
                             "Опыт от 2 лет. Вопросы: @promo_disabled"),
                }]

        async with sessions() as s:
            await repo.add_channel(s, "live_jobs")
            await repo.add_channel(s, "promo_disabled")
            disabled = await repo.get_channel(s, "promo_disabled")
            disabled.enabled = False
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            assert await repo.pending_unpushed(s) == []  # контакт — канал, не рекрутер

    async def test_footer_of_foreign_enabled_channel_blocked(self, cfg, sessions):
        """Сид-каналы (включённые) и так были в блок-листе — регрессия."""
        from worker.main import Worker

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                if name != "live_jobs":
                    return []
                return [{
                    "id": 11,
                    "created_at": utcnow().isoformat()[:19],
                    "text": ("Middle QA Engineer\nУдалённо.\nТестирование. "
                             "Опыт от 2 лет. Вопросы: @live_jobs"),
                }]

        async with sessions() as s:
            await repo.add_channel(s, "live_jobs")
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            assert await repo.pending_unpushed(s) == []


class TestHirifyContacts:
    def test_reveal_bot_username_filtered(self):
        """v1.5: контакты reveal от hirify с «bot»-юзернеймом — не рекрутер."""
        from worker.hirify import HirifyClient

        res = HirifyClient._parse_contacts({"contacts": [
            {"type": "telegram", "value": "@apply_helper_bot"},
            {"type": "telegram", "value": "@hr_real_guy"},
        ]})
        assert [c.value for c in res.contacts] == ["hr_real_guy"]

    def test_reveal_channel_post_link_kept(self):
        from worker.hirify import HirifyClient

        res = HirifyClient._parse_contacts({"contacts": [
            {"type": "telegram", "value": "https://t.me/some_ch/9"},
        ]})
        assert [c.kind for c in res.contacts] == ["channel"]
