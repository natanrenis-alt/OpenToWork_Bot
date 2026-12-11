"""v2.1 T8: локация вакансии из свободного текста.

Vacancy.location почти всегда пуст, если в посте нет метки «Локация:».
«офис в Лимасоле», «Гибрид, Москва», «Head of Product, fintech, Dubai»
и «Офис СПб» раньше давали пустую локацию — карточка не показывала
строку «Локация» (app/cards.py:_vac_facts показывает её только при
заполненном поле). Теперь parse_vacancy_text при пустой location после
разбора меток вызывает detect_location(body, work_format=...):
словарь городов, «уверенные» вхождения (маркер рядом / первая строка /
Onsite-Hybrid-релокация), до 2 канонических имён через « / ».
"""

from app.parsing import detect_location

from app.textparse import parse_vacancy_text

class TestDetectLocation:
    def test_limasol_with_office_marker(self):
        pv = parse_vacancy_text(
            "Affiliate Manager / Партнёрский менеджер\n"
            "ЗП 3000$ + бонусы, офис в Лимасоле, релокация\n"
            "@recruiter_olga", source="channel:x")
        assert pv.location == "Лимасол"

    def test_moscow_hybrid(self):
        pv = parse_vacancy_text(
            "Customer Support Agent (ночные смены). З/п 80 000 ₽ на руки. "
            "Гибрид, Москва. Резюме @casino_hr", source="channel:x")
        assert pv.location == "Москва"

    def test_dubai_first_line(self):
        pv = parse_vacancy_text(
            "Head of Product, fintech, Dubai. Salary AED 35-45k. "
            "CV to @jane_recruit", source="channel:x")
        assert pv.location == "Дубай"

    def test_spb_synonym(self):
        pv = parse_vacancy_text(
            "Middle QA Engineer (manual+auto). 150-200к. Контакт: @qa_hr. "
            "Офис СПб", source="channel:x")
        assert pv.location == "Санкт-Петербург"

    def test_label_location_not_overwritten(self):
        """Метка «Location: …» задана — detect_location не перезаписывает."""
        pv = parse_vacancy_text(
            "Senior Manager\nLocation: Malta / Cyprus\n"
            "ЗП 5000$, офис в Лимасоле. @hr_x", source="channel:x")
        assert pv.location == "Malta / Cyprus"

    def test_remote_no_location(self):
        pv = parse_vacancy_text(
            "Senior Python Developer. Удалёнка, $5000. @hr_anna",
            source="channel:x")
        assert pv.location == ""

    def test_moskovskaya_birja_negative(self):
        """«Московская» не матчится шаблоном москв(?:а|е|у|ы|ой); маркер
        «офис» есть, но города рядом нет."""
        pv = parse_vacancy_text(
            "Московская биржа ищет аналитика, офис не нужен, удалённо. "
            "ЗП от 150к. @moex_hr", source="channel:x")
        assert pv.location == ""

    def test_gruzovik_negative(self):
        """«Грузовик» не даёт Грузию: грузи\\w* не совпадает с «грузо…»."""
        pv = parse_vacancy_text(
            "Водитель грузовика, доставка по городу, график 2/2, оплата "
            "сдельная. @driver_hr", source="channel:x")
        assert pv.location == ""

class TestDetectLocationUnit:
    def test_two_cities_slash_order(self):
        """До 2 разных канонических имён в порядке появления, через « / »."""
        assert detect_location(
            "офис в Лимасоле или на Кипре, релокация за счёт компании") == \
            "Лимасол / Кипр"

    def test_no_confident_empty(self):
        """Город вне первой строки, без маркера и без Onsite/Hybrid —
        пусто (Remote и вторая строка не делают вхождение уверенным)."""
        assert detect_location(
            "Customer Support, тикеты, SLA, графики.\n"
            "Команда распределена между Ригой и Таллином, "
            "слёты раз в квартал", work_format="Remote") == ""

    def test_truncated_to_128(self):
        assert len(detect_location("офис: " + "Лимасол " * 50)[:200]) <= 128
