"""v1.5: вакансии из каналов получают ссылку на оригинал поста.

Воркер раньше не заполнял url: в карточке модерации «оригинал» не
появлялся никогда, а кандидат не мог проверить источник. Теперь постам
каналов ставится https://t.me/<канал>/<id поста>, ссылка «оригинал»
видна в подвале карточки кандидата, а в карточке модерации встречается
ровно один раз (переехала из строки источника в базовую карточку).
"""
from __future__ import annotations

from app import repo
from app.cards import vacancy_card_html
from app.models import utcnow
from app.parsing import ParsedVacancy, TGContact

VACANCY_TEXT = ("Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 лет, "
                "Django, PostgreSQL. Обязанности: разработка сервиса. "
                "Отклик: @hr_url_test")


def _pv(external_id: str, *, url: str = "") -> ParsedVacancy:
    return ParsedVacancy(
        source="channel:src_jobs" if url else "recruiter",
        external_id=external_id,
        title="Senior Python Developer",
        description="Удалённо. Опыт от 3 лет. Django, PostgreSQL.",
        contacts=[TGContact("username", "hr_url_test", "@hr_url_test",
                            "https://t.me/hr_url_test")],
        url=url)


class TestWorkerSetsUrl:
    async def test_channel_vacancy_gets_post_url(self, cfg, sessions):
        """Вакансия из поста канала несёт прямую ссылку на пост t.me."""
        from worker.main import Worker

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                if name != "src_jobs":
                    return []
                return [{"id": 7, "created_at": utcnow().isoformat()[:19],
                         "text": VACANCY_TEXT}]

        async with sessions() as s:
            await repo.add_channel(s, "src_jobs")
            # курсор уже стоит — иначе первый проход нового канала только
            # подпишется «на будущее», без вставок (v1.2)
            await repo.set_channel_cursor(s, "src_jobs", 5)
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            vacs = await repo.pending_unpushed(s)
            assert len(vacs) == 1
            assert vacs[0].url == "https://t.me/src_jobs/7"


class TestCardsShowOriginal:
    async def test_candidate_card_has_original_link(self, sessions):
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, _pv("tg:src_jobs/7", url="https://t.me/src_jobs/7"))
            await s.commit()
        card = vacancy_card_html(v, 0)
        assert 'href="https://t.me/src_jobs/7"' in card
        assert "оригинал" in card

    async def test_card_without_url_has_no_original(self, sessions):
        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, _pv("recruiter:1:abc"))
            await s.commit()
        assert "оригинал" not in vacancy_card_html(v, 0)

    async def test_moderation_card_single_original_link(self, sessions):
        """В карточке модерации «оригинал» ровно один раз: раньше ссылка
        была в строке источника, теперь — в подвале базовой карточки."""
        from app.adminbot import render_moderation_card

        async with sessions() as s:
            v = await repo.insert_parsed_vacancy(
                s, _pv("tg:src_jobs/9", url="https://t.me/src_jobs/9"))
            await s.commit()
        card = await render_moderation_card(v)
        assert card.count("оригинал") == 1
        assert 'href="https://t.me/src_jobs/9"' in card
        assert "Источник" in card
