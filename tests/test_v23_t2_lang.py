"""v2.3 T2: looks_english — одной доли латиницы мало.

Немецкий/польский/испанский/турецкий/французский тексты раньше проходили
языковой фильтр при VACANCY_LANGS=ru,en. Теперь нужны ещё английские
слова-маркеры (служебные слова + словарь вакансий).
"""
import pytest

from app.parsing import is_allowed_language

LANGS = ("ru", "en")

CASES = [
    # неанглийская латиница — фильтр отсекает
    ("Wir suchen einen Senior Python Entwickler (m/w/d), Remote, 5000 EUR. "
     "Kontakt: @hr_de", False),
    ("Poszukujemy Python developera, praca zdalna, 15000 PLN. Kontakt @hr_pl",
     False),
    ("Buscamos desarrollador Python senior, trabajo remoto, 4000 EUR. "
     "Contacto @hr_es", False),
    ("Senior Python geliştirici arıyoruz, uzaktan çalışma, 4000 USD. "
     "İletişim @hr_tr", False),
    ("Nous recherchons un développeur Python senior en télétravail, 4000 EUR. "
     "Contact @hr_fr", False),
    # английский — проходит
    ("Hiring Senior Go Developer, remote, $6k. DM @gohr", True),
    ("We are looking for a Middle QA Engineer to join our team. Salary 3000 EUR. "
     "Apply: @qa_hr", True),
    ("Affiliate Manager wanted. Remote. 4-6k USD. Contact @aff_hr", True),
    # русский — проходит (поведение для кириллицы НЕ меняем)
    ("Ищем Senior Backend Engineer (Go). Salary $6000-8000. Remote. Contact @gohr",
     True),
    ("Ищем Python разработчика, Django, удалёнка, 200к. Пишите @abc_hr", True),
    # украинский — по-прежнему «ru» (looks_russian не трогаем)
    ("Шукаємо Python розробника у продуктову команду. Зарплата від 3000$. "
     "Зв'язок: @hr_ua", True),
]


@pytest.mark.parametrize("text,expected", CASES)
def test_is_allowed_language(text: str, expected: bool) -> None:
    assert is_allowed_language(text, LANGS) is expected
