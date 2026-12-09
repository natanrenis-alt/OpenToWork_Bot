"""Тесты примитивов парсинга: зарплата, грейд, заголовок, дедуп, язык."""
from app.parsing import (
    clean_title, dedup_hash, dedup_token_set, detect_grade, detect_work_format,
    looks_russian, parse_salary, token_overlap,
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


class TestLooseDedupTokens:
    """v1.4: нечёткий дедуп — множества токенов и коэффициент пересечения."""

    BODY = (
        "Компания FinTech Labs ищет разработчика в команду платёжных решений. "
        "Обязанности: разработка микросервисов на FastAPI, код-ревью, "
        "участие в архитектуре. Требования: Python 3.11, asyncio, "
        "PostgreSQL, Docker, опыт от трёх лет. Условия: белая зарплата, "
        "ДМС, обучение за счёт компании."
    )

    def test_repost_with_shapka_and_tags_almost_same_set(self):
        """Шапка сверху + хэштеги снизу — множество почти то же (≥ 0.8)."""
        orig = dedup_token_set("Senior Python Developer", "", self.BODY)
        repost = dedup_token_set(
            "ВАКАНСИЯ ДНЯ ОТ ПАРТНЁРОВ",
            "",
            "Senior Python Developer\n" + self.BODY
            + "\n#удаленка #python #вакансии",
        )
        assert token_overlap(orig, repost) >= 0.8

    def test_different_vacancy_low_overlap(self):
        """Другая вакансия того же рекрутера — пересечение далеко ниже порога."""
        orig = dedup_token_set("Senior Python Developer", "", self.BODY)
        other = dedup_token_set(
            "Middle QA Engineer", "",
            "Компания FinTech Labs ищет тестировщика веб-сервисов. "
            "Обязанности: ручное и автотестирование, Selenium, pytest, "
            "написание тест-планов. Требования: опыт от двух лет, понимание "
            "REST API, базовый SQL. Условия: оформление по ТК, удалёнка.",
        )
        assert token_overlap(orig, other) < 0.8

    def test_mentions_urls_emojis_are_noise(self):
        """@упоминания, ссылки и эмодзи не влияют на множество токенов."""
        a = dedup_token_set("Dev", "", "текст вакансии про разработку")
        b = dedup_token_set("Dev", "",
                            "🔥 текст вакансии про разработку @hr_x "
                            "https://t.me/jobs")
        assert a == b or token_overlap(a, b) == 1.0

    def test_empty_sets(self):
        assert token_overlap(frozenset(), frozenset({"x"})) == 0.0
        assert token_overlap(frozenset(), frozenset()) == 0.0


class TestRussian:
    def test_russian_text(self):
        assert looks_russian("Ищем разработчика в команду, опыт от 3 лет, Python")

    def test_english_text(self):
        assert not looks_russian("We are looking for a senior engineer to join our team")

    def test_mixed_tech_russian(self):
        assert looks_russian("Требуется Python Developer: Django, PostgreSQL, Docker, "
                             "опыт коммерческой разработки от двух лет")
