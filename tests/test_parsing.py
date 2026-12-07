"""Тесты примитивов парсинга: зарплата, грейд, заголовок, дедуп, язык."""
from app.parsing import (
    clean_title, dedup_hash, detect_grade, detect_work_format,
    looks_russian, parse_salary,
)


class TestSalary:
    def test_range_dollars(self):
        assert parse_salary("Зарплата 3000-5000$") == "3 000 – 5 000 $"

    def test_from_rub(self):
        assert "150" in parse_salary("от 150к руб") and "₽" in parse_salary("от 150к руб")

    def test_postfix_currency(self):
        assert "USD" in parse_salary("2500 - 3500 USD/мес")

    def test_hourly(self):
        assert "/час" in parse_salary("$25/час")

    def test_not_a_salary(self):
        assert parse_salary("нужен опыт от 3 лет") == ""

    def test_usdt(self):
        assert "USDT" in parse_salary("2000-4000 usdt")


class TestGrade:
    def test_senior(self):
        assert detect_grade("ищем Senior Python Developer", "Senior Python Developer") == "senior"

    def test_c_level(self):
        assert detect_grade("CTO в iGaming компанию", "") == "c_level"

    def test_head_of_is_lead(self):
        assert detect_grade("Head of Marketing", "Head of Marketing") == "lead"

    def test_intern(self):
        assert detect_grade("стажёр в отдел продаж", "") == "intern"

    def test_unknown(self):
        assert detect_grade("менеджер проектов", "Менеджер") == ""


class TestWorkFormat:
    def test_remote(self):
        assert detect_work_format("Полностью удалённая работа") == "Remote"

    def test_hybrid(self):
        assert detect_work_format("гибрид 2/3") == "Hybrid"


class TestCleanTitle:
    def test_counter_line(self):
        assert clean_title("2696 #Вакансия #headOfSupport") == "Head of Support"

    def test_hashtag_tail(self):
        assert clean_title("Senior Dev #Web3 #Crypto") == "Senior Dev"

    def test_emoji_stripped(self):
        assert clean_title("📃Senior Product Manager") == "Senior Product Manager"


class TestDedup:
    def test_same_content_same_hash(self):
        assert dedup_hash("Senior Python Dev", "X Corp") == dedup_hash(
            "senior python dev!", "x corp")

    def test_different(self):
        assert dedup_hash("Python Dev", "A") != dedup_hash("QA Lead", "B")


class TestRussian:
    def test_russian_text(self):
        assert looks_russian("Ищем разработчика в команду, опыт от 3 лет, Python")

    def test_english_text(self):
        assert not looks_russian("We are looking for a senior engineer to join our team")

    def test_mixed_tech_russian(self):
        assert looks_russian("Требуется Python Developer: Django, PostgreSQL, Docker, "
                             "опыт коммерческой разработки от двух лет")
