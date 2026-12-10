"""v2.0 T2: normalize_title_line — очистка строки заголовка вакансии.

Прямые проверки функции (7 позитивных + 3 негативных примера) и две
интеграционные: нормализация применяется на всех путях заголовка
(метка «Должность:», fallback из первой содержательной строки), и
строка-источник заголовка уходит из description.
"""
from __future__ import annotations

import pytest

from app.textparse import normalize_title_line, parse_vacancy_text


@pytest.mark.parametrize("raw,expected", [
    # v2.0 T2: эмодзи-префикс срезается шагом (1)
    ("🔥 Senior Python Developer", "Senior Python Developer"),
    # хештеги (2) + «Ищем» (4) + хвост «в нашу команду» (5)
    ("#вакансия #удалёнка Ищем Senior Python Developer в нашу команду",
     "Senior Python Developer"),
    # приветствие (3) + «Требуется» (4) + хвост «в отдел маркетинга» (5)
    ("Здравствуйте! Требуется Middle Product Manager в отдел маркетинга",
     "Middle Product Manager"),
    # хвост «в компанию X» режется целиком, по границе слова
    ("Junior QA engineer в компанию X", "Junior QA engineer"),
    # скобочный суффикс переживает вырезание хвоста
    ("Ищем Middle Product Manager (crypto exchange) в нашу команду",
     "Middle Product Manager (crypto exchange)"),
    # второй хвост: «… в <слово> компании»
    ("Affiliate Manager в iGaming компании", "Affiliate Manager"),
    # «требуется» (4) + хвост (5) + заглавная для строчной кириллицы (7)
    ("требуется менеджер по продажам в нашу компанию", "Менеджер по продажам"),
])
def test_v20_t2_normalize_title_line(raw, expected):
    """v2.0 T2: нормализация строки заголовка — 7 примеров."""
    assert normalize_title_line(raw) == expected


@pytest.mark.parametrize("raw", [
    "Python Developer",        # чистый заголовок — не меняется
    "Head of Affiliate",       # «Affiliate» один не триггерит ничего
])
def test_v20_t2_unchanged(raw):
    """v2.0 T2: чистые заголовки остаются как есть."""
    assert normalize_title_line(raw) == raw


def test_v20_t2_tail_cut_at_word_boundary():
    """v2.0 T2: «Разработчик в команду Rust» — хвост режется по границе
    слова, а не посередине: остаётся целое «Разработчик»."""
    assert normalize_title_line("Разработчик в команду Rust") == "Разработчик"


def test_v20_t2_too_short_keeps_original():
    """v2.0 T2: вырезание оставило бы <5 символов — строка не трогается."""
    assert normalize_title_line("QA в команду X") == "QA в команду X"
    assert normalize_title_line("ab") == "ab"


class TestTitlePaths:
    async def test_label_path_normalized_and_removed_from_desc(self):
        """v2.0 T2: метка «Должность: …» — значение нормализуется,
        строка метки уходит из description."""
        pv = parse_vacancy_text(
            "Должность: Ищем Senior Python Developer в нашу команду\n"
            "Зарплата: 3000$\n"
            "Писать: @hr_t2")
        assert pv.title == "Senior Python Developer"
        assert "Должность" not in pv.description
        assert "в нашу команду" not in pv.title
        assert pv.description.startswith("Зарплата")

    async def test_fallback_path_normalized_and_removed_from_desc(self):
        """v2.0 T2: fallback-заголовок (первая содержательная строка)
        нормализуется, строка-источник уходит из description."""
        pv = parse_vacancy_text(
            "Требуется менеджер по продажам в нашу компанию. Срочно!\n"
            "Опыт от года.\n"
            "Писать: @hr_t2")
        # «требуется» срезано (4), хвост «в нашу компанию» срезан (5),
        # строчная кириллица получила заглавную (7)
        assert pv.title == "Менеджер по продажам"
        assert "Требуется" not in pv.description
        assert pv.description.startswith("Опыт от года")
