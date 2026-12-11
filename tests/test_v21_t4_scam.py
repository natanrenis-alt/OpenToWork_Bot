"""v2.1 T4: антискам — закрытие пропусков.

Девять новых правил в конец RULES (существующие не тронуты): работа на
телефоне/без вложений; оплата «N в день» без слова «доход»; аренда и
скупка карт/аккаунтов; «нужны карты/сим-карты»; гарантированный процент;
депозит от кандидата (англ.); оплата за лайки/простые задания; «без
опыта, оплата сразу»; «подробности в лс». Пороги прежние: >= 4 — пост не
принимается, 2–3 — предупреждение в карточке модерации. «Хорошие» тексты
(обычные вакансии индустрии) должны оставаться ниже флаговых 2 баллов —
если какое-то правило даёт им >= 2, оно ослабляется при реализации.
"""
import pytest

from app.scam import SCAM_FLAG_SCORE, scam_check

# (текст, ожидание «минимум столько баллов»)
SCAM_BAD = [
    ("Работа на телефоне без вложений 100$ в день, подробности в лс", 4),
    ("Hiring crypto trader, guaranteed 300% profit, deposit required", 4),
    ("Арендуем аккаунты и банковские карты, оплата сразу", 4),
    ("Куплю сим-карты, платим 1000 руб за штуку", 4),
    ("Remote assistant, earn $500 per day, send 100 USDT to start", 4),
    ("Ищем людей с банковскими картами для работы, 3000 руб в день", 4),
    ("Нужны люди для работы с банковскими картами, оплата сразу, 30к за смену", 2),
    ("Перевод средств, оплата 10% с суммы, нужны карты и сим-карты", 2),
    ("Простые задания в Telegram: лайки и подписки, оплата 500 руб за час", 2),
]

# обычные вакансии индустрии: должны давать < SCAM_FLAG_SCORE (2)
SCAM_GOOD = [
    "Affiliate Manager в iGaming. ЗП 3000$ + бонусы. Релокация на Кипр. "
    "Писать @hr_olga",
    "Payments Operations Specialist: работа с банковскими картами клиентов, "
    "чарджбэки, Visa/MC. Офис Москва. 150-200к. @hr_pay",
    "Fraud Analyst. Анализ транзакций, карточные схемы мошенничества, SQL. "
    "Удалёнка, $3000-4000. @hr_fraud",
    "Contractor Python dev: ставка 200$ в день, проект 3 месяца, удалённо. "
    "Писать @dev_hr_x",
    "Customer Support Agent, оплата 2 раза в месяц, обучение за счёт компании, "
    "график 2/2. 70-90к руб. @support_hr",
    "Trader (FX) in Limassol. Experience 2+ years, base + 20% of profit. "
    "CV to @hr_fx_ltd",
    "Account Manager (B2B), управление аккаунтами клиентов, KPI, "
    "зарплата 250-300к. @am_hr",
    "SMM-менеджер: ведение соцсетей, лайки, охваты, отчётность, "
    "ЗП от 80000 руб @smm_hr_anna",
    "QA Engineer. Тестирование мобильных приложений на телефонах и "
    "смартфонах, 120-160к @qa_boss",
    "Betting Analyst. Модель вероятностей, прибыль компании растёт на 30% "
    "в год. 4000-5000$ @bet_hr",
]


class TestNewScamRules:
    @pytest.mark.parametrize(("text", "min_score"), SCAM_BAD,
                             ids=[f"bad{i}" for i in range(len(SCAM_BAD))])
    def test_scam_texts_scored(self, text, min_score):
        verdict = scam_check(text)
        assert verdict.score >= min_score, (text, verdict)
        assert verdict.reasons, text

    @pytest.mark.parametrize("text", SCAM_GOOD,
                             ids=[f"good{i}" for i in range(len(SCAM_GOOD))])
    def test_good_texts_below_flag(self, text):
        verdict = scam_check(text)
        assert verdict.score < SCAM_FLAG_SCORE, (text, verdict)
