"""v2.6 T2: чаты-источники (бот-участник) — cyprusithr и другие.

Проверки: фильтры «только русский» и «только удалёнка», парсер
GROUP_SOURCES, полный конвейер ingest_group_message (БД: pending-вакансия
с external_id/URL), мидлварь бота (сообщение чата не доходит до
пользовательских хендлеров, бот молчит), правка «вакансия закрыта»,
троттл в группах молчит.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from aiogram.types import Chat, Message
from sqlalchemy import select

from app import repo
from app.config import _parse_group_sources
from app.distribution import Ctx
from app.group_sources import (
    handle_group_edit, ingest_group_message, is_remote_only,
)
from app.handlers.common import group_source_middleware
from app.models import Vacancy
from tests import tgmock

RU_VACANCY = (
    "Ищем Middle Python-разработчика в iGaming.\n"
    "Работа полностью удалённая.\n"
    "Зарплата: 3000$.\n"
    "Опыт от 2 лет, FastAPI, PostgreSQL.\n"
    "Пишите @hr_contact"
)
RU_OFFICE_VACANCY = (
    "Ищем Middle Python-разработчика в iGaming.\n"
    "Офис в Никосии, 5 дней в неделю.\n"
    "Зарплата: 3000$. Опыт от 2 лет.\n"
    "Пишите @hr_contact"
)
RU_HYBRID_VACANCY = RU_VACANCY.replace("Работа полностью удалённая.",
                                       "Гибрид: 2 дня в офисе.")
EN_VACANCY = (
    "We are hiring Middle Python Developer, fully remote.\n"
    "Salary: $3000. Experience 2+ years.\n"
    "Contact @hr_contact"
)


def group_msg(text: str, mid: int = 100, username: str = "cyprusithr",
              date: datetime | None = None) -> Message:
    return Message(
        message_id=mid, date=date or datetime.now(timezone.utc), text=text,
        chat=Chat(id=-1001234, type="supergroup", username=username),
        from_user=tgmock.tg_user(1, username="poster"))


class TestParseGroupSources:
    def test_default_names(self):
        assert _parse_group_sources("cyprusithr") == ("cyprusithr",)

    def test_variants(self):
        assert _parse_group_sources(
            "@CyprusIThr, t.me/s/other_chat, https://t.me/third") == (
            "cyprusithr", "other_chat", "third")

    def test_empty(self):
        assert _parse_group_sources("") == ()


class TestIsRemoteOnly:
    def test_ru_remote(self):
        assert is_remote_only(RU_VACANCY)

    def test_en_remote(self):
        assert is_remote_only(EN_VACANCY)

    def test_office_rejected(self):
        assert not is_remote_only(RU_OFFICE_VACANCY)

    def test_hybrid_rejected(self):
        assert not is_remote_only(RU_HYBRID_VACANCY)

    def test_empty_rejected(self):
        assert not is_remote_only("")

    def test_wfh_anywhere(self):
        assert is_remote_only("WFH, из любой точки мира, @hr")
        assert is_remote_only("Work from anywhere, ping @hr")


class TestIngest:
    @pytest.mark.asyncio
    async def test_inserted(self, cfg, sessions):
        async with sessions() as s:
            status = await ingest_group_message(
                s, cfg, "cyprusithr", 100, RU_VACANCY,
                datetime.now(timezone.utc))
            await s.commit()
        assert status == "inserted"
        async with sessions() as s:
            v = (await s.execute(select(Vacancy).where(
                Vacancy.external_id == "tg:cyprusithr/100"))).scalar_one()
            assert v.status == "pending"
            assert v.source == "channel:cyprusithr"
            assert v.url == "https://t.me/cyprusithr/100"

    @pytest.mark.asyncio
    async def test_duplicate(self, cfg, sessions):
        async with sessions() as s:
            assert await ingest_group_message(
                s, cfg, "cyprusithr", 101, RU_VACANCY,
                datetime.now(timezone.utc)) == "inserted"
            await s.commit()
        async with sessions() as s:
            # тот же текст снова (другой message_id) — дубликат по отпечатку
            assert await ingest_group_message(
                s, cfg, "cyprusithr", 102, RU_VACANCY,
                datetime.now(timezone.utc)) == "dup"

    @pytest.mark.asyncio
    async def test_filters(self, cfg, sessions):
        now = datetime.now(timezone.utc)
        async with sessions() as s:
            # старьё (за окном свежести каналов)
            assert await ingest_group_message(
                s, cfg, "cyprusithr", 1, RU_VACANCY,
                now - timedelta(days=cfg.channel_fresh_days + 2)) == "old"
            # не вакансия
            assert await ingest_group_message(
                s, cfg, "cyprusithr", 2, "Всем привет, как дела?",
                now) == "not_vacancy"
            # английский — чаты только на русском
            assert await ingest_group_message(
                s, cfg, "cyprusithr", 3, EN_VACANCY, now) == "lang"
            # офис — не удалёнка
            assert await ingest_group_message(
                s, cfg, "cyprusithr", 4, RU_OFFICE_VACANCY, now) == "not_remote"
            # гибрид — не удалёнка
            assert await ingest_group_message(
                s, cfg, "cyprusithr", 5, RU_HYBRID_VACANCY, now) == "not_remote"
            # вакансия без прямого контакта
            assert await ingest_group_message(
                s, cfg, "cyprusithr", 6,
                RU_VACANCY.replace("Пишите @hr_contact", ""), now) == "no_contact"

    @pytest.mark.asyncio
    async def test_scam_blocked(self, cfg, sessions):
        """Блок-балл антискама (≥ SCAM_BLOCK_SCORE) — в модерацию не тащим.
        Текст из тестов v1.7 T3 (SCAM_DETAIL + маркеры удалёнки/зарплаты,
        чтобы прошли более ранние фильтры)."""
        scam = ("Удалённая подработка, зарплата 5000 в день. "
                "Нужно внести депозит 3000 руб. Гарантированный доход. "
                "Пишите @hr_scam")
        async with sessions() as s:
            status = await ingest_group_message(
                s, cfg, "cyprusithr", 7, scam, datetime.now(timezone.utc))
        assert status == "scam"

    @pytest.mark.asyncio
    async def test_auto_trust_gives_auto_approve(self, cfg, sessions):
        """История одобрений канала + чистый текст → вакансия сразу
        approved (автодоверие v2.0 T6, той же функцией, что у каналов)."""
        cfg = replace(cfg, auto_trust_enabled=True, auto_trust_min_decided=5)
        async with sessions() as s:
            # канал(чат) cyprusithr: 5 человеческих одобрений за последние дни
            from app.models import Vacancy as V
            from app.textparse import parse_vacancy_text
            for i in range(5):
                pv = parse_vacancy_text(
                    RU_VACANCY.replace("@hr_contact", f"@hr_{i}")
                    + f"\nНабор №{i + 1}.",
                    source="channel:cyprusithr",
                    external_id=f"tg:cyprusithr/{1000 + i}")
                await repo.insert_parsed_vacancy(s, pv)
                v = (await s.execute(select(V).where(
                    V.external_id == f"tg:cyprusithr/{1000 + i}"))).scalar_one()
                v.status = "approved"
                v.decided_by = 8111750343  # человек, не автоодобрение (≠ 0)
            await s.commit()
        async with sessions() as s:
            status = await ingest_group_message(
                s, cfg, "cyprusithr", 200, RU_VACANCY + " новая",
                datetime.now(timezone.utc))
            await s.commit()
        assert status == "inserted"
        async with sessions() as s:
            v = (await s.execute(select(Vacancy).where(
                Vacancy.external_id == "tg:cyprusithr/200"))).scalar_one()
            assert v.status == "approved"


class TestEditClose:
    @pytest.mark.asyncio
    async def test_edit_closes(self, cfg, sessions):
        async with sessions() as s:
            await ingest_group_message(
                s, cfg, "cyprusithr", 300, RU_VACANCY,
                datetime.now(timezone.utc))
            await s.commit()
        async with sessions() as s:
            v = (await s.execute(select(Vacancy).where(
                Vacancy.external_id == "tg:cyprusithr/300"))).scalar_one()
            v.status = "approved"
            await s.commit()
        async with sessions() as s:
            assert await handle_group_edit(
                s, "cyprusithr", 300, "Вакансия закрыта, спасибо всем")
            await s.commit()
        async with sessions() as s:
            v = (await s.execute(select(Vacancy).where(
                Vacancy.external_id == "tg:cyprusithr/300"))).scalar_one()
            assert v.status == "closed"

    @pytest.mark.asyncio
    async def test_edit_ignores_normal_text(self, cfg, sessions):
        async with sessions() as s:
            assert not await handle_group_edit(
                s, "cyprusithr", 301, "Обновили зарплату: 3500$")


class TestMiddleware:
    # v2.6 T3: в общем cfg fixture теперь group_sources=() (изоляция от
    # сети) — тестам мидлвари нужен конфиг с включённым источником
    @pytest.fixture
    def cfg_g(self, cfg):
        return replace(cfg, group_sources=("cyprusithr",))

    def _ctx(self, cfg, sessions, main_bot, admin_bot) -> Ctx:
        return Ctx(cfg=cfg, sessions=sessions, bot=main_bot,
                   admin_bot=admin_bot)

    @pytest.mark.asyncio
    async def test_group_message_ingested_handler_not_called(
            self, cfg_g, sessions):
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")
        ctx = self._ctx(cfg_g, sessions, main_bot, admin_bot)
        called = []

        async def handler(event, data):
            called.append(event)

        m = group_msg(RU_VACANCY, mid=400)
        await group_source_middleware(handler, m, {"ctx": ctx})
        assert not called  # пользовательские хендлеры не зовутся
        async with sessions() as s:
            assert (await s.execute(select(Vacancy).where(
                Vacancy.external_id == "tg:cyprusithr/400"))).scalar_one()

    @pytest.mark.asyncio
    async def test_non_source_group_passthrough(self, cfg, sessions):
        """Сообщение из чата, которого нет в GROUP_SOURCES — обычный путь."""
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")
        ctx = self._ctx(cfg, sessions, main_bot, admin_bot)
        called = []

        async def handler(event, data):
            called.append(event)

        m = group_msg("спам из другого чата", mid=401, username="somechat")
        await group_source_middleware(handler, m, {"ctx": ctx})
        assert called == [m]

    @pytest.mark.asyncio
    async def test_private_passthrough(self, cfg, sessions):
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")
        ctx = self._ctx(cfg, sessions, main_bot, admin_bot)
        called = []

        async def handler(event, data):
            called.append(event)

        m = tgmock.msg("привет", uid=42)
        await group_source_middleware(handler, m, {"ctx": ctx})
        assert called == [m]

    @pytest.mark.asyncio
    async def test_no_reply_to_chat(self, cfg_g, sessions):
        """Бот НИКОГДА не отвечает в чат-источник (44k участников)."""
        main_bot = tgmock.make_bot("111111:main")
        admin_bot = tgmock.make_bot("222222:admin")
        ctx = self._ctx(cfg_g, sessions, main_bot, admin_bot)

        async def handler(event, data):
            raise AssertionError("не должен вызываться")

        m = group_msg("не вакансия вообще", mid=402)
        await group_source_middleware(handler, m, {"ctx": ctx})
        # MockSession не делает реальных отправок; упавший ingest не роняет
        # мидлварь и не отвечает в чат
        m2 = group_msg(RU_VACANCY, mid=403)
        await group_source_middleware(handler, m2, {"ctx": ctx})
