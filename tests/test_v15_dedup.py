"""v1.5: нечёткий дедуп больше не режет разные вакансии одной компании.

Правило «пересечение ≥ 0.8 по меньшему множеству» (v1.4) принимало за
репост шаблонное описание с ДРУГОЙ должностью: ~95% общих токенов при
1–2 заменённых словах — и вторая вакансия молча терялась. Теперь репост
узнаётся по ВЛОЖЕННОСТИ множеств: исходный текст целиком лежит в
репосте (шапка/хэштеги только добавляют токены). Заменённый токен
(должность, грейд, стек) разрушает вложимость — это другая вакансия;
отредактированный репост тогда доезжает до модерации видимым дублем.
"""
from __future__ import annotations

from app import repo
from app.models import utcnow
from app.parsing import dedup_token_set, token_set_contains
from app.textparse import parse_vacancy_text

TEMPLATE = (
    "Компания Beta Corp — международный продукт в сфере финтеха.\n"
    "Условия: белая зарплата, ДМС, обучение за счёт компании, гибкое "
    "расписание, оплачиваемый отпуск.\n"
    "Процессы: прозрачное управление, ревью кода, ежеквартальные "
    "конференции, внутренние хакатоны.\n"
    "Оформление: по ТК, удалённая работа из любой точки мира."
)


def _pv(text: str, external_id: str):
    return parse_vacancy_text(
        text, source="channel:jobs", external_id=external_id,
        posted_at_iso=utcnow().isoformat()[:19])


class TestTokenSetContains:
    def test_repost_with_additions_is_contained(self):
        """Шапка сверху + хэштеги снизу — исходное множество целиком
        лежит в репосте: это репост."""
        orig = dedup_token_set("Data Engineer", "", TEMPLATE)
        repost = dedup_token_set(
            "ВАКАНСИЯ НЕДЕЛИ", "", "Data Engineer\n" + TEMPLATE
            + "\n#удаленка #вакансии")
        assert token_set_contains(orig, repost)

    def test_replaced_word_breaks_containment(self):
        """Заменённое слово (другая должность в том же шаблоне) —
        вложимости нет: это другая вакансия, не репост."""
        a = dedup_token_set("Data Engineer", "", TEMPLATE)
        b = dedup_token_set("Data Analyst", "", TEMPLATE)
        assert not token_set_contains(a, b)

    def test_empty_sets(self):
        assert not token_set_contains(frozenset(), frozenset({"x"}))
        assert not token_set_contains(frozenset(), frozenset())


class TestTemplateCompanyDifferentPositions:
    async def test_second_position_survives(self, session):
        """Сценарий из баг-репорта: одна компания, шаблонное описание,
        разные должности, тот же рекрутер — раньше пересечение ~0.95
        глушило вторую вакансию как «репост», теперь обе в базе."""
        v1 = await repo.insert_parsed_vacancy(
            session, _pv(f"Data Engineer\n{TEMPLATE}\nОтклик: @beta_hr",
                         "tg:jobs/100"))
        v2 = await repo.insert_parsed_vacancy(
            session, _pv(f"Data Analyst\n{TEMPLATE}\nОтклик: @beta_hr",
                         "tg:jobs/101"))
        assert v1 is not None
        assert v2 is not None  # v1.4: здесь был None — вакансия терялась

    async def test_grade_word_change_survives(self, session):
        """Middle → Senior в той же компании с тем же шаблоном — разные
        вакансии (раньше ~0.97 пересечения и тихая потеря)."""
        v1 = await repo.insert_parsed_vacancy(
            session, _pv(f"Middle Python Developer\n{TEMPLATE}\n"
                         "Отклик: @beta_hr", "tg:jobs/110"))
        v2 = await repo.insert_parsed_vacancy(
            session, _pv(f"Senior Python Developer\n{TEMPLATE}\n"
                         "Отклик: @beta_hr", "tg:jobs/111"))
        assert v1 is not None and v2 is not None


class TestRepostStillDeduped:
    async def test_repost_with_shapka_is_dup(self, session):
        """Флагманский сценарий v1.4 жив: репост с шапкой и хэштегами
        (только добавления токенов) не проходит как новая вакансия."""
        v1 = await repo.insert_parsed_vacancy(
            session, _pv(f"Data Engineer\n{TEMPLATE}\nОтклик: @beta_hr",
                         "tg:jobs/200"))
        assert v1 is not None
        dup = await repo.insert_parsed_vacancy(
            session, _pv("🔥 ВАКАНСИЯ НЕДЕЛИ 🔥\n"
                         "Data Engineer\n" + TEMPLATE + "\nОтклик: @beta_hr"
                         "\n#удаленка #вакансии",
                         "tg:jobs2/201"))
        assert dup is None

    async def test_edited_repost_becomes_visible_duplicate(self, session):
        """Осознанная цена v1.5: репост с заменённым словом больше не
        глушится тихо — он доезжает до модерации видимым дублем
        (модератор увидит две похожие карточки и отклонит лишнюю)."""
        v1 = await repo.insert_parsed_vacancy(
            session, _pv(f"Data Engineer\n{TEMPLATE}\nОтклик: @beta_hr",
                         "tg:jobs/210"))
        edited = await repo.insert_parsed_vacancy(
            session, _pv("🔥 ВАКАНСИЯ НЕДЕЛИ 🔥\n"
                         "Data Engineer\n"
                         + TEMPLATE.replace("гибкое расписание",
                                            "гибкий график")
                         + "\nОтклик: @beta_hr\n#удаленка",
                         "tg:jobs2/211"))
        assert v1 is not None and edited is not None
