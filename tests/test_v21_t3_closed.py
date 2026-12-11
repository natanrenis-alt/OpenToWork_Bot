"""v2.1 T3: ложные срабатывания «вакансия закрыта».

Старая альтернатива `|не\\s+актуальн\\w*` в _CLOSED_RE была слишком
широкой: пост «Senior Python Developer… Если вакансия вам не актуальна —
перешлите друзьям» отбрасывался как закрытый. Новый _CLOSED_RE требует
слово вакансия/позиция/набор перед «закрыт/заполнен/неактуальн»,
добавил английские filled и accepting, а вежливые обороты «если
вакансия вам не актуальна» / «if» / «когда» отрезаются негативными
просмотрами назад. worker/main.py (CLOSED_MARKERS) не тронут.
"""
import pytest

from app.textparse import _CLOSED_RE, looks_like_vacancy

CLOSED_POSITIVE = [
    "❌ Вакансия закрыта",
    "вакансия неактуальна, спасибо",
    "Вакансия уже не актуальна",
    "Позиция закрыта",
    "Нашли сотрудника!",
    "Vacancy closed",
    "This position is now filled",
    "Набор закрыт",
    "вакансия заполнена",
    "We are no longer hiring for this role",
]

CLOSED_NEGATIVE = [
    "Если вакансия не актуальна, поделитесь с друзьями",
    "Ищем QA. Набор открыт до конца месяца",
    "Резюме, которое не актуально, обновите",
]

# >80 символов, маяки вакансии, но с вежливой фразой про «не актуальна»
LONG_VACANCY = (
    "Senior Python Developer в финтех-компанию. Remote, $5000. "
    "Опыт от 3 лет, Django, PostgreSQL. Отклик: @hr_anna. "
    "Если вакансия вам не актуальна — перешлите друзьям, вдруг пригодится."
)


class TestClosedRe:
    @pytest.mark.parametrize("text", CLOSED_POSITIVE)
    def test_closed_markers(self, text):
        assert _CLOSED_RE.search(text), text

    @pytest.mark.parametrize("text", CLOSED_NEGATIVE)
    def test_not_closed(self, text):
        assert not _CLOSED_RE.search(text), text

    def test_long_vacancy_with_polite_phrase_is_vacancy(self):
        """Длинный пост с «Если вакансия вам не актуальна — перешлите»
        остаётся вакансией (маяки: $5000 и контакт)."""
        assert len(LONG_VACANCY) > 80
        assert "Senior Python Developer" in LONG_VACANCY
        assert "Remote" in LONG_VACANCY
        assert "$5000" in LONG_VACANCY
        assert "@hr_anna" in LONG_VACANCY
        assert looks_like_vacancy(LONG_VACANCY)
