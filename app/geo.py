"""v2.2 T7: гео-словарь и определение стран по тексту.

Словарь COUNTRIES: код ISO-2 (в нижнем регистре) → алиасы (рус/англ
названия страны и основные города). countries_in(text) находит все
страны в тексте (регистр не важен, совпадение по границам слов — как
_B/_E в app/scam.py, с поддержкой кириллицы); короткие алиасы до 3
символов («РФ», «UK», «US», «США», «ОАЭ») — только в точной форме и
регистре, иначе «us»/«in» ловились бы в каждом втором тексте.
country_code(text) возвращает код страны с самым ранним вхождением —
им определяется локация вакансии и страна анкеты.
"""
from __future__ import annotations

import re

# границы слова: буквенно-цифровые (латиница/кириллица/цифры/подчёркивание)
# не должны прилегать к алиасу ни слева, ни справа
_B = r"(?<![\wа-яё])"
_E = r"(?![\wа-яё])"

COUNTRIES: dict[str, tuple[str, ...]] = {
    "ru": ("Россия", "Российская Федерация", "РФ", "Russia",
           "Москва", "Moscow", "Санкт-Петербург", "СПб", "Питер",
           "Saint Petersburg", "Petersburg", "Новосибирск", "Екатеринбург"),
    "ua": ("Украина", "Ukraine", "Киев", "Kyiv", "Kiev", "Одесса", "Odesa"),
    "by": ("Беларусь", "Белоруссия", "Belarus", "Минск", "Minsk", "Гомель"),
    "kz": ("Казахстан", "Kazakhstan", "Алматы", "Almaty", "Астана",
           "Astana", "Караганда"),
    "ge": ("Грузия", "Georgia", "Тбилиси", "Tbilisi", "Батуми", "Batumi"),
    "am": ("Армения", "Armenia", "Ереван", "Yerevan"),
    "az": ("Азербайджан", "Azerbaijan", "Баку", "Baku"),
    "uz": ("Узбекистан", "Uzbekistan", "Ташкент", "Tashkent"),
    "kg": ("Кыргызстан", "Киргизия", "Киргизстан", "Kyrgyzstan",
           "Бишкек", "Bishkek"),
    "md": ("Молдова", "Moldova", "Кишинёв", "Кишинев", "Chisinau", "Кишинэу"),
    "rs": ("Сербия", "Serbia", "Белград", "Belgrade", "Нови-Сад", "Novi Sad"),
    "me": ("Черногория", "Montenegro", "Подгорица", "Podgorica", "Будва"),
    "tr": ("Турция", "Turkey", "Türkiye", "Турция́", "Стамбул", "Istanbul",
           "Анталья", "Antalya", "Истанбул"),
    "ae": ("ОАЭ", "UAE", "United Arab Emirates", "Эмираты",
           "Дубай", "Dubai", "Абу-Даби", "Abu Dhabi", "Sharjah", "Шарджа"),
    "cy": ("Кипр", "Cyprus", "Лимассол", "Limassol", "Никосия", "Nicosia"),
    "mt": ("Мальта", "Malta", "Валлетта", "Valletta", "Слима"),
    "pl": ("Польша", "Poland", "Варшава", "Warsaw", "Краков", "Krakow",
           "Вроцлав", "Wroclaw"),
    "cz": ("Чехия", "Czech", "Прага", "Prague", "Брно", "Brno"),
    "de": ("Германия", "Germany", "Берлин", "Berlin", "Мюнхен", "Munich",
           "Гамбург", "Hamburg"),
    "es": ("Испания", "Spain", "Мадрид", "Madrid", "Барселона", "Barcelona",
           "Малага", "Malaga"),
    "pt": ("Португалия", "Portugal", "Лиссабон", "Lisbon", "Порту", "Porto"),
    "bg": ("Болгария", "Bulgaria", "София", "Sofia"),
    "ro": ("Румыния", "Romania", "Бухарест", "Bucharest"),
    "hu": ("Венгрия", "Hungary", "Будапешт", "Budapest"),
    "lt": ("Литва", "Lithuania", "Вильнюс", "Vilnius"),
    "lv": ("Латвия", "Latvia", "Рига", "Riga"),
    "ee": ("Эстония", "Estonia", "Таллин", "Tallinn"),
    "th": ("Таиланд", "Thailand", "Бангкок", "Bangkok", "Пхукет", "Phuket"),
    "id": ("Индонезия", "Indonesia", "Бали", "Bali", "Джакарта", "Jakarta"),
    "vn": ("Вьетнам", "Vietnam", "Ханой", "Hanoi", "Хошимин"),
    "ph": ("Филиппины", "Philippines", "Манила", "Manila", "Себу", "Cebu"),
    "in": ("Индия", "India", "Мумбаи", "Mumbai", "Бангалор", "Bangalore",
           "Delhi", "Гоа"),
    "us": ("США", "USA", "US", "America", "Америка", "Нью-Йорк", "New York",
           "Майами", "Miami", "Лос-Анджелес", "San Francisco"),
    "gb": ("Великобритания", "Британия", "Англия", "UK", "United Kingdom",
           "Britain", "England", "Лондон", "London", "Манчестер", "Manchester"),
}


def _alias_re(alias: str) -> re.Pattern:
    """Алиас → регекспа с границами слова.

    До 3 символов — точная форма и регистр («РФ», «UK», «US»): короткие
    последовательности в нижнем регистре слишком шумные (us/in/ам).
    Длиннее — регистр не важен.
    """
    body = re.escape(alias)
    if len(alias) <= 3:
        return re.compile(rf"{_B}{body}{_E}")
    return re.compile(rf"{_B}{body}{_E}", re.IGNORECASE)


# предкомпилированные алиасы: код → [(алиас, регекспа)]
_COMPILED: dict[str, tuple[tuple[str, re.Pattern], ...]] = {
    code: tuple((a, _alias_re(a)) for a in aliases)
    for code, aliases in COUNTRIES.items()
}


def countries_in(text: str) -> set[str]:
    """Коды всех стран, упомянутых в тексте.

    Регистр не важен (кроме алиасов до 3 символов), совпадение — по
    границам слов: «Moscow» даёт ru, а «Индонезии» — не id (склонение не
    матчится; локации вакансий обычно именительный падеж).
    """
    found: set[str] = set()
    if not text:
        return found
    for code, aliases in _COMPILED.items():
        for _alias, rx in aliases:
            if rx.search(text):
                found.add(code)
                break
    return found


def country_code(text: str) -> str:
    """Код страны с самым ранним вхождением в тексте, иначе "".

    «Кипр / Мальта» → cy (Кипр первым), «удалённо, офис в Белграде» → rs.
    """
    best_code, best_pos = "", -1
    if not text:
        return best_code
    for code, aliases in _COMPILED.items():
        for _alias, rx in aliases:
            m = rx.search(text)
            if m is not None and (best_pos < 0 or m.start() < best_pos):
                best_code, best_pos = code, m.start()
    return best_code
