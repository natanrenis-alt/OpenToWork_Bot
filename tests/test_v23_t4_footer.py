"""v2.3 T4: подпись «наш канал» в футере — не контакт рекрутера.

Пост с 2 контактами рекрутера и 2 упоминаниями каналов в футере
(«Больше вакансий в нашем канале: @a и партнёрский @b») раньше считался
дайджестом (≥3 личных контактов) и отбрасывался; если не становился
дайджестом — каналы попадали в карточку как «рекрутеры». Теперь строка
с признаком футера и без признака контакта контактов не даёт.
"""
import pytest

from app.textparse import collect_contacts, looks_like_digest_post

CASES = [
    (
        "Affiliate Manager в iGaming, ЗП $3000-4000, удалённо.\n"
        "Писать: @hr_anna или @hr_boris\n"
        "Больше вакансий в нашем канале: @igaming_jobs_daily и партнёрский @cpa_vac_hub",
        ["hr_anna", "hr_boris"],
        False,
    ),
    (
        "Python dev, 4000 EUR, remote.\n"
        "Apply: @hr_one\n"
        "Subscribe: t.me/jobs_channel_x",
        ["hr_one"],
        False,
    ),
    (
        "Support, 1500 EUR.\n"
        "Подпишись на канал @cy_jobs\n"
        "Заявки: @cy_hr",
        ["cy_hr"],
        False,
    ),
    (
        "Менеджер, Москва\n"
        "Контакт: @mgr_hr\n"
        "Наш канал с вакансиями @mgr_jobs",
        ["mgr_hr"],
        False,
    ),
    (
        # в одной строке есть признак контакта («резюме») — оставляем оба
        "QA Engineer, 3000$.\n"
        "Резюме и вопросы: @qa_hr, канал: @qa_channel",
        ["qa_hr", "qa_channel"],
        False,
    ),
    (
        "Python dev\n"
        "@hr_a @hr_b @hr_c",
        ["hr_a", "hr_b", "hr_c"],
        True,
    ),
]


@pytest.mark.parametrize("text,usernames,digest", CASES)
def test_footer_channel_is_not_contact(text: str, usernames: list[str],
                                       digest: bool) -> None:
    got = [x.value for x in collect_contacts(text) if x.kind == "username"]
    assert got == usernames
    assert looks_like_digest_post(text) is digest
