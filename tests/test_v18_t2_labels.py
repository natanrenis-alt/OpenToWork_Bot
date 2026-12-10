"""v1.8 T2: метки «Поле: значение» с эмодзи-префиксом и расширенные ключи.

Раньше «🏢 Компания: Рога и копыта» не распознавалась: _LABEL_RE
допускал 📍 только у location. Теперь общий _LABEL_LEAD (0–N групп из
≤4 небуквенных символов: эмодзи, •, ▪️, ✅, -, –) стоит во всех трёх
регулярках, плюс новые ключи (профессия, организация, страна, офис…).
"""
from app.textparse import parse_vacancy_text


class TestEmojiPrefixedLabels:
    def test_company_with_office_emoji(self):
        v = parse_vacancy_text(
            "Продакт-менеджер\n🏢 Компания: Рога и копыта\n@pm_hr_x")
        assert v.company == "Рога и копыта"
        assert v.title == "Продакт-менеджер"

    def test_all_three_labels_with_emoji(self):
        v = parse_vacancy_text(
            "✅ Должность: QA Engineer\n▪️ Компания: Acme\n"
            "📍 Город: Киев\n@qa_hr")
        assert v.title == "QA Engineer"
        assert v.company == "Acme"
        assert v.location == "Киев"

    def test_multiple_emoji_prefix(self):
        # подряд несколько эмодзи-групп — тоже метка
        v = parse_vacancy_text(
            "🔥💼 Должность: Sales Manager\nКомпания: BetCo\n@sm_hr")
        assert v.title == "Sales Manager"

    def test_dash_bullet_prefix(self):
        # маркер списка «-» — тоже допустимый префикс
        v = parse_vacancy_text(
            "Middle Python Dev\n- Компания: Acme Corp\n@py_hr_x")
        assert v.company == "Acme Corp"

    def test_location_pin_emoji_still_works(self):
        v = parse_vacancy_text("Data Analyst\n📍 Локация: Кипр\n@da_hr")
        assert v.location == "Кипр"


class TestNewLabelKeys:
    def test_title_profession(self):
        v = parse_vacancy_text(
            "Профессия: Backend Developer\nКомпания: X\n@be_hr")
        assert v.title == "Backend Developer"

    def test_title_specialnost(self):
        v = parse_vacancy_text(
            "Специальность: Аналитик\nКомпания: X\n@an_hr")
        assert v.title == "Аналитик"

    def test_title_latin_vacancy(self):
        v = parse_vacancy_text(
            "Vacancy: Growth Hacker\nCompany: Acme\n@gh_hr")
        assert v.title == "Growth Hacker"

    def test_company_organizatsiya(self):
        v = parse_vacancy_text(
            "Middle QA\nОрганизация: Рога и копыта\n@qa_hr_x")
        assert v.company == "Рога и копыта"

    def test_company_zakazchik(self):
        v = parse_vacancy_text(
            "Middle QA\nЗаказчик: Acme Ltd\n@qa_hr_x")
        assert v.company == "Acme Ltd"

    def test_company_with_dash_employer(self):
        v = parse_vacancy_text(
            "Middle QA\nКомпания-работодатель: BetCo\n@qa_hr_x")
        assert v.company == "BetCo"

    def test_location_strana(self):
        v = parse_vacancy_text("DevOps\nСтрана: Германия\n@devops_hr")
        assert v.location == "Германия"

    def test_location_ofis(self):
        v = parse_vacancy_text("DevOps\nОфис: Лимасол\n@devops_hr")
        assert v.location == "Лимасол"

    def test_location_gde(self):
        v = parse_vacancy_text("DevOps\nГде: удалённо\n@devops_hr")
        assert v.location == "удалённо"


class TestLabelRegressions:
    def test_plain_labels_unchanged(self):
        v = parse_vacancy_text(
            "Должность: Middle QA\nКомпания: QATest\nЛокация: Кипр\n"
            "Описание: тестирование web-приложений, Selenium. Писать: @qa_hr")
        assert v.title == "Middle QA"
        assert v.company == "QATest"
        assert v.location == "Кипр"

    def test_latin_labels_unchanged(self):
        v = parse_vacancy_text(
            "Title: Go Developer\nCompany: Acme\nLocation: Berlin\n@go_hr")
        assert v.title == "Go Developer"
        assert v.company == "Acme"
        assert v.location == "Berlin"

    def test_from_company_label_unchanged(self):
        v = parse_vacancy_text(
            "Middle QA\nОт компании: Acme\n@qa_hr_x")
        assert v.company == "Acme"

    def test_word_with_lead_chars_not_label(self):
        # «12.» — цифра не входит в _LABEL_LEAD: метка не срабатывает,
        # заголовок берётся как раньше (до первого конца предложения)
        v = parse_vacancy_text(
            "12. Должность менеджера: ведение проектов\nКомпания: X\n@mm_hr")
        assert v.company == "X"
        assert v.title == "12"
