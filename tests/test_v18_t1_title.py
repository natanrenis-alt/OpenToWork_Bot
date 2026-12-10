"""v1.8 T1: заголовок вакансии — приветствия и вводные не съедают должность.

Раньше «Всем привет! Открыта вакансия …» давало title «Всем привет»:
резка по концу предложения срабатывала РАНЬШЕ удаления префиксов.
Теперь: a) приветствие убирается из начала строки (строка-только-приветствие
→ следующая содержательная), b) вводные префиксы («Мы ищем крутого …»)
срезаются ДО резки по предложению, c) резка по концу предложения,
d) отрезается хвост условий («…, от 5000 usd», «…. €70-90k»).
Плюс « at » — разделитель «Должность at Компания» (заглавная, ≤3 слова,
скобки в компанию не идут).
"""
from app.textparse import parse_vacancy_text


class TestGreetingAndPrefixes:
    """Таблица кейсов из задачи (title / company)."""

    def test_greeting_then_vacancy_word(self):
        v = parse_vacancy_text(
            "Всем привет! Открыта вакансия\n\nPython backend разработчик\n"
            "Удалённо\n@hr_python")
        assert v.title == "Python backend разработчик"
        assert v.company == ""

    def test_hiring_at_company(self):
        v = parse_vacancy_text(
            "Hiring! Senior Backend Engineer at Acme (Berlin / Remote EU). "
            "€70-90k. DM @acme_jobs")
        assert v.title == "Senior Backend Engineer"
        assert v.company == "Acme"

    def test_greeting_verb_prefix_adjective_cond_tail(self):
        v = parse_vacancy_text(
            "Привет! Мы ищем крутого Team Lead по трафику (arbitrage), "
            "от 5000 usd. Писать в лс @boss_media")
        assert v.title == "Team Lead по трафику (arbitrage)"
        assert v.company == ""

    def test_verb_prefix_sentence_cut(self):
        v = parse_vacancy_text(
            "Ищем Affiliate Manager в iGaming. Офис Лимасол. Оклад $3000. "
            "@igaming_hr_kate")
        assert v.title == "Affiliate Manager в iGaming"
        assert v.company == ""

    def test_regression_plain_header(self):
        v = parse_vacancy_text(
            "Middle QA engineer\nFintech startup\nЗП 150-200к\n@qa_hunter")
        assert v.title == "Middle QA engineer"
        assert v.company == ""

    def test_regression_emoji_label_company(self):
        v = parse_vacancy_text(
            "🔥 Senior Python Developer (Remote)\nКомпания: BetCo\n@hr_anna")
        assert "Senior Python Developer" in v.title
        assert v.company == "BetCo"


class TestGreetingRe:
    def test_greeting_only_line_falls_to_next(self):
        v = parse_vacancy_text("Привет!\nData Engineer\nудалённо\n@de_hr")
        assert v.title == "Data Engineer"

    def test_double_greeting(self):
        v = parse_vacancy_text(
            "Привет, друзья! Мы ищем опытного Java Developer, от 3000$. "
            "@java_hr")
        assert v.title == "Java Developer"

    def test_latin_greetings(self):
        for greet in ("Hello!", "Hi!", "Hey!"):
            v = parse_vacancy_text(f"{greet} We are looking for Go Developer. "
                                   f"@go_hr_x")
            assert v.title == "Go Developer", greet

    def test_dobry_den(self):
        v = parse_vacancy_text(
            "Добрый день! В команду требуется Product Manager. @pm_hr_xx")
        assert v.title == "Product Manager"

    def test_hi_not_inside_hiring(self):
        # «hi» не должно выхватывать начало «Hiring» — \b в _GREETING_RE;
        # сам «Hiring!» срезается глагольным префиксом
        v = parse_vacancy_text("Hiring! Scala Developer. Remote. @scala_hr")
        assert v.title == "Scala Developer"

    def test_privetstvuem_not_stripped(self):
        # «привет» не должно матчить «Приветствуем» — реальное слово;
        # если \b нет, из «Приветствуем» выкусится «Привет» и останется
        # «ствуем вас в команду»
        v = parse_vacancy_text(
            "Приветствуем вас в команду! DevOps Engineer. @devops_hr")
        # v2.0 T2: normalize_title_line дополнительно срезает хвост
        # «в команду» — «Приветствуем» остаётся целым (\b работает)
        assert v.title == "Приветствуем вас"


class TestPrefixOnlyLine:
    def test_opened_vacancy_only_line(self):
        # строка целиком — вводная фраза: заголовка в ней нет
        v = parse_vacancy_text("Открыта вакансия\nRust Developer\n@rust_hr")
        assert v.title == "Rust Developer"

    def test_looking_for(self):
        v = parse_vacancy_text("Looking for Node.js Developer. @node_hr_x")
        assert v.title == "Node.js Developer"

    def test_opened_position(self):
        v = parse_vacancy_text("Открыта позиция QA Automation. @qa_hr_x")
        assert v.title == "QA Automation"

    def test_v_komandu_ishem(self):
        v = parse_vacancy_text(
            "В команду ищем опытного BI Analyst, до 4000 usd. @bi_hr_x")
        assert v.title == "BI Analyst"


class TestCondTail:
    def test_ot_salary_tail(self):
        v = parse_vacancy_text(
            "Senior PHP Developer, от 2500$. Офис. @php_hr_x")
        assert v.title == "Senior PHP Developer"

    def test_currency_after_dot(self):
        # «.» не перед пробелом — обычная резка по предложению не берёт,
        # хвост условий ловит «.€»
        v = parse_vacancy_text("Golang Developer.€4000. Remote. @go_hr_yy")
        assert v.title == "Golang Developer"

    def test_do_tail(self):
        v = parse_vacancy_text("Marketing Manager, до 30 лет, Москва. @mm_hr")
        assert v.title == "Marketing Manager"


class TestAtSplit:
    def test_at_capital_right(self):
        v = parse_vacancy_text("Backend Engineer at Acme. Remote. @hr_acme_x")
        assert v.title == "Backend Engineer"
        assert v.company == "Acme"

    def test_at_lowercase_right_not_split(self):
        # правая часть со строчной — не компания
        v = parse_vacancy_text("Manager at large team. @hr_x")
        assert "at" in v.title.lower()

    def test_at_too_many_words_not_split(self):
        # правая часть >3 слов — не разделитель
        v = parse_vacancy_text(
            "Analyst at Big Financial Company Group Here. @hr_x")
        assert v.title.startswith("Analyst at")

    def test_at_with_parens_location(self):
        v = parse_vacancy_text(
            "Senior Backend Engineer at Acme (Berlin / Remote EU). €70-90k. "
            "DM @acme_jobs")
        assert v.title == "Senior Backend Engineer"
        assert v.company == "Acme"          # скобки не попали в компанию
        assert "Berlin" not in v.company
