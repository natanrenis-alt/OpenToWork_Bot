"""Тесты карточек: лимит длины, панели, счётчик лайков."""
from app.cards import candidate_card_caption, vacancy_card_html
from app.models import CandidateProfile, Vacancy


def make_vacancy(**kw) -> Vacancy:
    base = dict(
        id=1, source="channel:test", external_id="tg:test/1",
        title="Senior Python Developer", company="Acme Corp",
        salary="3 000 – 5 000 $", work_format="Remote", employment="Full-time",
        grade="senior", location="Serbia",
        description="Ищем в команду опытного разработчика.\n\n" + "Требования: Python, Django. " * 300,
        skills=["python", "django"],
        contact_kind="username", contact_value="hr_acme",
        contact_display="@hr_acme", contact_url="https://t.me/hr_acme",
        extra_contacts=[],
    )
    base.update(kw)
    return Vacancy(**base)


def make_candidate(**kw) -> CandidateProfile:
    base = dict(
        user_id=42, display_name="Анна Ковалёва", title="Account Manager",
        about="Опыт в iGaming 4 года. " + "Вела ключевых партнёров. " * 60,
        country="Черногория", links="https://linkedin.com/in/anna",
        contact="@anna", roles=["account_manager"], levels=["senior"],
        photo_blob=None, cv_blob=b"PDF",
    )
    base.update(kw)
    return CandidateProfile(**base)


class TestVacancyCard:
    def test_fits_classic_limit(self):
        html = vacancy_card_html(make_vacancy(), likes=12)
        import re
        visible = re.sub(r"<[^>]+>", "", html)
        assert len(visible) <= 4096

    def test_panels_present(self):
        html = vacancy_card_html(make_vacancy(), likes=3)
        assert "<blockquote>" in html
        assert "Senior Python Developer" in html
        assert "@hr_acme" in html
        assert "❤️ 3" in html
        assert "expandable" in html  # полное описание сворачивается

    def test_channel_contact(self):
        v = make_vacancy(contact_kind="channel", contact_display="jobs/123",
                         contact_url="https://t.me/jobs/123")
        html = vacancy_card_html(v)
        assert "Канал рекрутера" in html

    def test_no_likes_no_footer_count(self):
        html = vacancy_card_html(make_vacancy(), likes=0)
        assert "❤️" not in html


class TestCandidateCard:
    def test_caption(self):
        c = make_candidate()
        cap = candidate_card_caption(c, likes=5)
        assert "Анна Ковалёва — Account Manager" in cap
        assert "Senior" in cap
        assert "Черногория" in cap
        assert "❤️ 5" in cap
        assert "expandable" in cap

    def test_caption_fits(self):
        c = make_candidate(about="Пара слов. " * 800)
        cap = candidate_card_caption(c)
        import re
        visible = re.sub(r"<[^>]+>", "", cap)
        assert len(visible) <= 4096
