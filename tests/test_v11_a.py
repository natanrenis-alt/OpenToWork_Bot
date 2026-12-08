"""Блок A (v1.1): парсеры — формат работы, зарплата, грейд, заголовок,
закрытые вакансии/дайджесты, reply-цитаты t.me/s, языки вакансий.

Каждый кейс — из ручного воспроизведения багов ТЗ (A1–A7).
"""
from __future__ import annotations

from app.config import Config
from app.parsing import (
    detect_grade, detect_work_format, is_allowed_language, looks_english,
    looks_russian, parse_salary,
)
from app.tg_channels import parse_channel_html
from app.textparse import (
    looks_like_digest_post, looks_like_vacancy, parse_vacancy_text,
)
from worker.hirify import Card, worth_taking


# ---------------------------------------------------------------- A1

class TestWorkFormat:
    def test_udalenka_words(self):
        assert detect_work_format("Формат: удалёнка") == "Remote"
        assert detect_work_format("удаленка") == "Remote"
        assert detect_work_format("#удаленка") == "Remote"
        assert detect_work_format("Удалённая работа") == "Remote"

    def test_distant_words(self):
        assert detect_work_format("Дистанционная работа из Португалии") == "Remote"

    def test_office_or_remote_is_hybrid(self):
        assert detect_work_format("Формат: офис или удалённо") == "Hybrid"

    def test_hybrid_slash_remote(self):
        assert detect_work_format("hybrid/remote") == "Hybrid"

    def test_global_remote(self):
        assert detect_work_format("Global Remote") == "Global Remote"

    def test_office_manager_is_not_onsite(self):
        assert detect_work_format("Офис-менеджер, Москва") == ""

    def test_office_administrator_is_not_onsite(self):
        assert detect_work_format("Требуется офис администратор в отель") == ""

    def test_real_office_is_onsite(self):
        assert detect_work_format("Работа в офисе в Лимасоле") == "Onsite"

    def test_work_from_home(self):
        assert detect_work_format("Work from home twice a week") == "Remote"

    def test_first_1500_chars_only(self):
        # формат указан после 1500-го символа — не должен распознаться
        filler = "Описаниe обязанностей. " * 80
        assert detect_work_format(filler + "Удалённо") == ""


# ---------------------------------------------------------------- A2

class TestSalary:
    def test_eur_word(self):
        assert parse_salary("З/П: от 4000 EUR") == "от 4 000 EUR"

    def test_k_suffix_on_both_bounds_usd(self):
        assert parse_salary("зарплата 3к-4к usd") == "3 000 – 4 000 USD"

    def test_k_suffix_on_upper_bound_only(self):
        assert parse_salary("3-4к $") == "3 000 – 4 000 $"

    def test_eur_symbol_prefix(self):
        assert parse_salary("€2500–3500") == "2 500 – 3 500 EUR"

    def test_evro_word(self):
        assert parse_salary("2000 евро") == "2 000 EUR"

    def test_gbp(self):
        assert parse_salary("от 1500 GBP") == "от 1 500 GBP"

    def test_space_separated_k(self):
        assert parse_salary("3 к – 4 к") == "3 000 – 4 000 ₽"

    def test_preserved_100_150k(self):
        assert parse_salary("100-150к") == "100 000 – 150 000 ₽"

    def test_preserved_do_3000_usd(self):
        assert parse_salary("до 3000 usd") == "до 3 000 USD"

    def test_preserved_usdt_net(self):
        assert parse_salary("5000-7000 USDT net") == "5 000 – 7 000 USDT"

    def test_preserved_200k(self):
        assert parse_salary("Оклад: 200к") == "200 000 ₽"

    def test_currency_elsewhere_in_line(self):
        # валюта стоит в той же строке, но не вплотную к числу
        assert parse_salary("Ставка (EUR): 4000-5000") == "4 000 – 5 000 EUR"

    def test_default_rub_only_without_other_currency(self):
        # в тексте есть доллары — ₽ по умолчанию не подставляем
        assert parse_salary("Зарплата 100-150к\nКомандировки оплачиваются в USD") == ""

    def test_negatives(self):
        assert parse_salary("Опыт от 3 лет") == ""
        assert parse_salary("в команде 20 человек") == ""
        assert parse_salary("ООО, 2024 год") == ""


# ---------------------------------------------------------------- A3

class TestGradeLead:
    def test_lead_generation_is_not_lead(self):
        assert detect_grade("Lead Generation Manager", "Lead Generation Manager") == ""
        assert detect_grade("Lead Generation Manager в Affiliate команду", "") == ""

    def test_lead_gen_specialist(self):
        assert detect_grade("Lead Gen Specialist", "") == ""

    def test_menedzher_po_lidogeneracii(self):
        assert detect_grade("Менеджер по лидогенерации", "") == ""

    def test_team_lead(self):
        assert detect_grade("Team Lead Python", "") == "lead"

    def test_timlid(self):
        assert detect_grade("Тимлид QA", "Тимлид QA") == "lead"

    def test_head_of_crm(self):
        assert detect_grade("Head of CRM", "") == "lead"

    def test_rukovoditel_only_in_title(self):
        assert detect_grade("", "Руководитель отдела продаж") == "lead"

    def test_rukovoditel_in_body_is_not_grade(self):
        assert detect_grade("подчиняетесь руководителю отдела", "Менеджер") == ""

    def test_middle_senior(self):
        assert detect_grade("Middle/Senior Python", "Middle/Senior Python") == "senior"

    def test_other_grades_still_work(self):
        assert detect_grade("стажёр в отдел продаж", "") == "intern"
        assert detect_grade("CTO в iGaming компанию", "") == "c_level"


# ---------------------------------------------------------------- A4

class TestTitleFallback:
    def test_no_mid_word_cut(self):
        pv = parse_vacancy_text(
            "Ищем Senior Python Developer (Django, FastAPI) в крипто-проект. "
            "Remote. ЗП 4500-6000 USD. Писать @ivan_hr")
        assert pv.title == "Senior Python Developer (Django, FastAPI) в крипто-проект"

    def test_company_inline_ishet(self):
        pv = parse_vacancy_text(
            "Компания Fortuna ищет Middle QA Engineer. Удаленка. Опыт от 2 лет.")
        assert pv.title == "Middle QA Engineer"
        assert pv.company == "Fortuna"

    def test_company_limit_80(self):
        long_name = "A" * 100
        pv = parse_vacancy_text(
            f"Компания {long_name} ищет Middle QA Engineer. Удаленка. Опыт от 2 лет.")
        assert len(pv.company) == 80

    def test_long_line_cut_on_space(self):
        line = "Senior " + "verylongword " * 17
        pv = parse_vacancy_text(line)
        assert len(pv.title) <= 91
        assert pv.title.endswith("…")
        # не посреди слова: перед «…» — пробел или начало было целым словом
        assert not pv.title.endswith(("verylongwor", "verylongwo"))

    def test_verb_prefixes_stripped(self):
        for prefix in ("Ищем", "Требуется", "Нужен", "Нужна", "Hiring",
                       "We are hiring", "В поиске"):
            pv = parse_vacancy_text(
                f"{prefix} Python Developer в банк. Зарплата от 3000 USD. Писать @hr_x")
            assert pv.title == "Python Developer в банк", prefix

    def test_short_after_strip_kept(self):
        # после удаления префикса остаётся < 5 символов — не удаляем
        pv = parse_vacancy_text("Ищем QA. Требуется опыт от 3 лет. Писать @hr_qa_x")
        assert pv.title


# ---------------------------------------------------------------- A5

class TestClosedAndDigest:
    def test_closed_vacancy_rejected(self):
        assert not looks_like_vacancy(
            "❌ Вакансия закрыта (Python Developer). Спасибо! "
            "Актуальные вакансии у @hr_main")

    def test_closed_english(self):
        assert not looks_like_vacancy(
            "This position is closed. Thank you for your interest! "
            "Contact @hr_main for other openings")

    def test_nashli_sotrudnika(self):
        assert not looks_like_vacancy(
            "Вакансию закрыли — нашли сотрудника. Спасибо всем! @hr_main")

    def test_digest_post_rejected(self):
        text = ("Открытые вакансии: 1. Python Developer — @a_hr1 "
                "2. QA — @b_hr22 3. DevOps — @c_hr333")
        assert looks_like_digest_post(text)
        assert not looks_like_vacancy(text)

    def test_digest_case_insensitive_values(self):
        # один и тот же контакт в разном регистре — это ОДИН контакт
        text = ("Вакансии: 1. Dev — @hr_one 2. QA — @Hr_One 3. ML — @hr_three")
        assert not looks_like_digest_post(text)

    def test_single_contact_vacancy_ok(self):
        text = ("Ищем Python Developer в iGaming. Опыт от 2 лет, FastAPI, ставки. "
                "Зарплата 3000-5000 USD. Писать @hr_betpro")
        assert looks_like_vacancy(text)

    def test_two_contacts_vacancy_ok(self):
        text = ("Ищем Python Developer в iGaming. Опыт от 2 лет, FastAPI. "
                "Зарплата 3000-5000 USD. Писать @hr_one или @hr_two")
        assert looks_like_vacancy(text)

    def test_zakrytie_sdelok_is_not_closed_marker(self):
        text = ("В обязанности входит закрытие сделок и закрытие месяца — "
                "финансовый менеджер, опыт от 3 лет, Excel, отчетность. "
                "Зарплата от 2000 USD. Контакты: @x_hr")
        assert looks_like_vacancy(text)


# ---------------------------------------------------------------- A6

REPLY_HTML = """
<div class="tgme_widget_message_wrap" data-post="testch/123">
<div class="tgme_widget_message_body">
<a class="tgme_widget_message_reply" href="https://t.me/testch/100">
<div class="tgme_widget_message_author_name">X</div>
<div class="tgme_widget_message_text js-message_reply_text">ЦИТАТА</div>
</a>
<div class="tgme_widget_message_text js-message_text">ТЕКСТ ПОСТА @hr_x</div>
</div>
</div>
"""


class TestReplyQuote:
    def test_reply_text_not_in_post(self):
        posts = parse_channel_html(REPLY_HTML)
        assert len(posts) == 1
        assert "ЦИТАТА" not in posts[0]["text"]
        assert "ТЕКСТ ПОСТА @hr_x" in posts[0]["text"]

    def test_div_reply_block_not_in_post(self):
        # reply-блок может быть и div — вложенные div не сбивают парсер
        html = REPLY_HTML.replace(
            '<a class="tgme_widget_message_reply" href="https://t.me/testch/100">',
            '<div class="tgme_widget_message_reply">'
        ).replace("</a>\n<div class=\"tgme_widget_message_text js-message_text\"",
                  "</div>\n<div class=\"tgme_widget_message_text js-message_text\"")
        posts = parse_channel_html(html)
        assert posts and "ЦИТАТА" not in posts[0]["text"]
        assert "ТЕКСТ ПОСТА" in posts[0]["text"]


# ---------------------------------------------------------------- A7

EN_POST = ("Hiring: Customer Support Specialist (English C1). "
           "Salary $1200. Apply: @jobs_hr_bot")
RU_POST = ("Ищем менеджера поддержки в iGaming. Опыт от года. "
           "Зарплата 1000-1500 USD. Писать @hr_ru")


class TestLanguages:
    def test_looks_english(self):
        assert looks_english(EN_POST)
        assert not looks_english(RU_POST)

    def test_looks_russian_still_works(self):
        assert looks_russian(RU_POST)
        assert not looks_russian(EN_POST)

    def test_is_allowed_language(self):
        assert is_allowed_language(RU_POST, ("ru", "en"))
        assert is_allowed_language(RU_POST, ("ru",))
        assert not is_allowed_language(EN_POST, ("ru",))
        assert is_allowed_language(EN_POST, ("ru", "en"))
        assert is_allowed_language(EN_POST, ())

    def test_config_default_ru_en(self):
        cfg = Config(bot_token="1:t", admin_bot_token="2:t")
        assert cfg.vacancy_langs == ("ru", "en")

    def test_config_env_override(self, monkeypatch):
        monkeypatch.setenv("VACANCY_LANGS", "ru")
        cfg = Config(bot_token="1:t", admin_bot_token="2:t")
        assert cfg.vacancy_langs == ("ru",)

    def test_worth_taking_langs(self):
        card = Card(vacancy_id=1, slug="a-b", source="telegram",
                    title="Customer Support Specialist",
                    tldr="English C1 required, night shifts")
        assert not worth_taking(card, langs=("ru",))
        assert worth_taking(card, langs=("ru", "en"))
        ru_card = Card(vacancy_id=2, slug="b-c", source="telegram",
                       title="Менеджер поддержки",
                       tldr="Опыт от года, график сменный")
        assert worth_taking(ru_card, langs=("ru",))
        assert worth_taking(ru_card, langs=("ru", "en"))
