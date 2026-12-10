"""v1.7 T3: антискам и «закрыто» — обязательны и для автоодобрения, и для hirify.

Раньше посты с score 2–3 (SCAM_FLAG_SCORE ≤ score < SCAM_BLOCK_SCORE) в
каналах с auto_approve попадали в общий пул БЕЗ модерации, а в hirify_pass
антискам и проверка «вакансия закрыта» не применялись вовсе. Теперь:
флаг антискама гасит автоодобрение (пост/карточка идут в pending), скам
(score ≥ 4) и «закрытые» карточки hirify получают надгробие ещё ДО
запроса контактов — бесплатные попытки не тратятся.
"""
from dataclasses import replace

from sqlalchemy import select

from app import repo
from app.models import SeenExternalId, Vacancy, utcnow
from tests.test_spec_e import VACANCY_POST, make_worker

CH = "auto_jobs"

# score 2 (правило «доход «в день» на старте») — флаг, не блок
FLAG_POST = ("Python Developer (подработка)\nДоход от 5000 в день, выплаты "
             "ежедневно.\nОпыт от года. Отклик: @hr_flag")

SCAM_DETAIL = ("Нужно внести депозит 3000 руб. Гарантированный доход. "
               "Пишите @hr_scam")
CLOSED_DETAIL = ("Полный текст вакансии: обязанности, требования, условия. "
                 "Вакансия закрыта, спасибо всем откликнувшимся.")
FLAG_DETAIL = "Полный текст вакансии на русском. Доход от 5000 в день."
CLEAN_DETAIL = "Полный текст вакансии на русском " * 5


def _post(pid: int, text: str) -> dict:
    return {"id": pid, "created_at": utcnow().isoformat()[:19], "text": text}


async def _auto_channel(s, name: str, cursor: int = 4) -> None:
    ch = await repo.add_channel(s, name)
    ch.auto_approve = True
    await repo.set_channel_cursor(s, name, cursor)
    await s.commit()


class TestChannelAutoApproveScam:
    async def test_flagged_post_stays_pending(self, cfg, sessions):
        """Пост с score 2–3 в auto-канале → pending, а не approved:
        «возможный скам» должен видеть модератор."""
        async with sessions() as s:
            await _auto_channel(s, CH)
        worker = make_worker(cfg, {CH: [_post(5, FLAG_POST)]})
        async with sessions() as s:
            await worker.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            v = await s.scalar(select(Vacancy).where(
                Vacancy.external_id == f"tg:{CH}/5"))
            assert v is not None
            assert v.status == "pending"

    async def test_clean_post_auto_approved(self, cfg, sessions):
        """Чистый пост в auto-канале по-прежнему сразу approved."""
        async with sessions() as s:
            await _auto_channel(s, CH)
        worker = make_worker(cfg, {CH: [_post(5, VACANCY_POST["text"])]})
        async with sessions() as s:
            await worker.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            v = await s.scalar(select(Vacancy).where(
                Vacancy.external_id == f"tg:{CH}/5"))
            assert v is not None
            assert v.status == "approved"

    async def test_filter_disabled_keeps_auto_approve(self, cfg, sessions):
        """SCAM_FILTER_ENABLED=false: флаг не гасит автоодобрение
        (фильтр выключен явно — прежнее поведение)."""
        cfg = replace(cfg, scam_filter_enabled=False)
        async with sessions() as s:
            await _auto_channel(s, CH)
        worker = make_worker(cfg, {CH: [_post(5, FLAG_POST)]})
        async with sessions() as s:
            await worker.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            v = await s.scalar(select(Vacancy).where(
                Vacancy.external_id == f"tg:{CH}/5"))
            assert v is not None
            assert v.status == "approved"


class TestHirifyScamAndClosed:
    def _mk_worker(self, cfg, fake):
        from worker.main import Worker

        async def _client():
            return fake

        w = Worker(cfg, channel_pause=0)
        w._ensure_hirify_logged_in = _client  # type: ignore[method-assign]
        return w

    def _mk_card(self, vid: int, slug: str):
        from worker.hirify import Card

        return Card(vacancy_id=vid, slug=slug, source="telegram",
                    title="Менеджер поддержки", tldr="Опыт от года",
                    created_at=utcnow().isoformat())

    async def _no_sleep(self, monkeypatch):
        async def _sleep(sec):
            return None

        monkeypatch.setattr("worker.main.asyncio.sleep", _sleep)

    async def test_scam_card_tombstoned_before_contacts(self, cfg, sessions,
                                                        monkeypatch):
        """Карточка со score ≥ 4: не вставлена, надгробие есть,
        fetch_contacts НЕ вызывался (бесплатные попытки не потрачены)."""
        from worker.hirify import ContactsResult, TGContact

        await self._no_sleep(monkeypatch)
        card = self._mk_card(301, "scam-card")

        class Fake:
            def __init__(self):
                self.contacts_calls: list[str] = []

            async def fetch_catalog(self, params):
                return [card]

            async def fetch_detail(self, slug):
                return {"clear_text": SCAM_DETAIL}

            async def fetch_contacts(self, slug):
                self.contacts_calls.append(slug)
                return ContactsResult(contacts=(
                    TGContact("username", "hr_301", "@hr_301",
                              "https://t.me/hr_301", "reveal"),))

        fake = Fake()
        w = self._mk_worker(cfg, fake)
        async with sessions() as s:
            inserted, skipped = await w.hirify_pass(s)
            await s.commit()
        assert inserted == 0 and skipped == 1
        assert fake.contacts_calls == []
        async with sessions() as s:
            assert await s.get(SeenExternalId, "hirify:301") is not None
            assert await s.scalar(select(Vacancy).where(
                Vacancy.external_id == "hirify:301")) is None

    async def test_closed_card_tombstoned_before_contacts(self, cfg, sessions,
                                                          monkeypatch):
        """Карточка с «вакансия закрыта» в деталях: то же — надгробие,
        контакты не дёргаются, вакансии нет."""
        from worker.hirify import ContactsResult, TGContact

        await self._no_sleep(monkeypatch)
        card = self._mk_card(302, "closed-card")

        class Fake:
            def __init__(self):
                self.contacts_calls: list[str] = []

            async def fetch_catalog(self, params):
                return [card]

            async def fetch_detail(self, slug):
                return {"clear_text": CLOSED_DETAIL}

            async def fetch_contacts(self, slug):
                self.contacts_calls.append(slug)
                return ContactsResult(contacts=(
                    TGContact("username", "hr_302", "@hr_302",
                              "https://t.me/hr_302", "reveal"),))

        fake = Fake()
        w = self._mk_worker(cfg, fake)
        async with sessions() as s:
            inserted, skipped = await w.hirify_pass(s)
            await s.commit()
        assert inserted == 0 and skipped == 1
        assert fake.contacts_calls == []
        async with sessions() as s:
            assert await s.get(SeenExternalId, "hirify:302") is not None
            assert await s.scalar(select(Vacancy).where(
                Vacancy.external_id == "hirify:302")) is None

    async def test_flag_score_kills_hirify_auto_approve(self, cfg, sessions,
                                                        monkeypatch):
        """HIRIFY_AUTO_APPROVE=true + score 2–3 в деталях → pending:
        автоодобрение hirify тоже подчиняется флагу антискама."""
        from worker.hirify import ContactsResult, TGContact

        await self._no_sleep(monkeypatch)
        cfg = replace(cfg, hirify_auto_approve=True)
        card = self._mk_card(303, "flag-card")

        class Fake:
            async def fetch_catalog(self, params):
                return [card]

            async def fetch_detail(self, slug):
                return {"clear_text": FLAG_DETAIL}

            async def fetch_contacts(self, slug):
                return ContactsResult(contacts=(
                    TGContact("username", "hr_303", "@hr_303",
                              "https://t.me/hr_303", "reveal"),))

        w = self._mk_worker(cfg, Fake())
        async with sessions() as s:
            inserted, _ = await w.hirify_pass(s)
            await s.commit()
        assert inserted == 1
        async with sessions() as s:
            v = await s.scalar(select(Vacancy).where(
                Vacancy.external_id == "hirify:303"))
            assert v is not None
            assert v.status == "pending"

    async def test_clean_card_auto_approved(self, cfg, sessions,
                                            monkeypatch):
        """Чистая карточка при HIRIFY_AUTO_APPROVE=true — по-прежнему
        сразу approved (флаг не мешает чистым)."""
        from worker.hirify import ContactsResult, TGContact

        await self._no_sleep(monkeypatch)
        cfg = replace(cfg, hirify_auto_approve=True)
        # title с распознаваемой ролью: автоодобрение требует ролей
        card = self._mk_card(304, "clean-card")
        card.title = "Python разработчик"

        class Fake:
            async def fetch_catalog(self, params):
                return [card]

            async def fetch_detail(self, slug):
                return {"clear_text": CLEAN_DETAIL}

            async def fetch_contacts(self, slug):
                return ContactsResult(contacts=(
                    TGContact("username", "hr_304", "@hr_304",
                              "https://t.me/hr_304", "reveal"),))

        w = self._mk_worker(cfg, Fake())
        async with sessions() as s:
            inserted, _ = await w.hirify_pass(s)
            await s.commit()
        assert inserted == 1
        async with sessions() as s:
            v = await s.scalar(select(Vacancy).where(
                Vacancy.external_id == "hirify:304"))
            assert v is not None
            assert v.status == "approved"
