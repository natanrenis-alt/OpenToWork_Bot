"""Тесты разбора свободного текста вакансий (посты каналов, ввод рекрутера)."""
from app.textparse import looks_like_vacancy, parse_vacancy_text

VACANCY_TEXT = """Senior Account Manager | BetTech

📍 Удалённо
💵 3000-5000$

Ищем в команду опытного аккаунт-менеджера для работы с партнёрами
в iGaming-направлении.

Обязанности:
— ведение и развитие партнёрской базы
— переговоры и оптимизация конверсий

Требования:
— опыт в беттинге от 2 лет
— английский B2+

Резюме: @hr_bettech
"""

SEEKER_TEXT = """Ищу работу Python разработчика. Моё резюме в профиле,
готов рассмотреть вакансии на удалёнке, опыт 3 года."""


class TestLooksLikeVacancy:
    def test_real_vacancy(self):
        assert looks_like_vacancy(VACANCY_TEXT)

    def test_short_noise(self):
        assert not looks_like_vacancy("Привет, есть вопрос по боту")

    def test_seeker_is_not_vacancy(self):
        assert not looks_like_vacancy(SEEKER_TEXT + " " * 100)


class TestParseVacancyText:
    def test_full_parse(self):
        v = parse_vacancy_text(VACANCY_TEXT, source="channel:test",
                               external_id="tg:test/1")
        assert v.title.startswith("Senior Account Manager")
        assert v.company == "BetTech"
        assert "3 000" in v.salary
        assert v.work_format == "Remote"
        assert v.grade == "senior"
        assert v.has_direct_contact
        assert v.primary_contact.value == "hr_bettech"
        assert v.source == "channel:test"

    def test_labels(self):
        v = parse_vacancy_text(
            "Должность: Middle QA\nКомпания: QATest\nЛокация: Кипр\n"
            "Описание: тестирование web-приложений, Selenium. Писать: @qa_hr")
        assert v.title == "Middle QA"
        assert v.company == "QATest"
        assert v.location == "Кипр"
        assert v.grade == "middle"

    def test_never_crashes(self):
        v = parse_vacancy_text("")
        assert v is not None
        v2 = parse_vacancy_text("случайный\nнабор\nстрок 123 @@@ ###")
        assert v2 is not None

    def test_counter_title_skipped(self):
        v = parse_vacancy_text("2696 #Вакансия #Вакансии\nData Analyst\n"
                               "удалённо, 2000$, опыт SQL. Отклик: @data_hr")
        assert v.title == "Data Analyst"
