"""Словарь ролей (профессий) + теггинг вакансий + матчинг кандидат ↔ вакансия.

Роль = слаг + человекочитаемое название + набор ключевых слов (RU/EN).
Теггинг: роль «прилипает» к вакансии, если её ключи найдены в заголовке
(вес 3), навыках (2) или начале описания (1) — нужно набрать ≥3.
Матчинг: кандидат и вакансия совместимы, если пересекаются роли И грейды
(грейд вакансии неизвестен — не отсекаем), либо у кандидата want_all.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Role:
    slug: str
    title: str
    keys: tuple[str, ...]   # слова-признаки (регистр не важен, границы слов)


ROLES: tuple[Role, ...] = (
    Role("python", "Python Developer",
         ("python", "пайтон", "django", "fastapi", "flask")),
    Role("frontend", "Frontend Developer",
         ("frontend", "front-end", "front end", "фронтенд", "react", "vue", "angular", "верстальщик", "вёрстка")),
    Role("backend", "Backend Developer",
         ("backend", "back-end", "back end", "бэкенд", "бэкэнд")),
    Role("fullstack", "Fullstack Developer",
         ("fullstack", "full-stack", "full stack", "фулстек", "фулстак")),
    Role("mobile", "Mobile Developer",
         ("mobile", "мобильн", "ios", "android", "андроид", "flutter", "react native", "swift", "kotlin")),
    Role("qa", "QA / Тестировщик",
         ("qa", "тестировщик", "aqa", "automation qa", "quality assurance", "sdet")),
    Role("devops", "DevOps / SRE",
         ("devops", "sre", "kubernetes", "k8s", "терраформ", "terraform", "админ linux", "sysadmin")),
    Role("data_analyst", "Data Analyst",
         ("data analyst", "аналитик данных", "bi analyst", "bi-аналитик", "dashboard", "дашборд", "sql analyst")),
    Role("data_science", "Data Science / ML",
         ("data scientist", "machine learning", "ml engineer", "машинное обучение", "data science", "нейросет", "llm")),
    Role("support", "Техподдержка / Support",
         ("support", "техподдержк", "тех.поддержк", "техподдер", " helpdesk", "ligne support", "линия поддержки")),
    Role("product", "Product Manager",
         ("product manager", "продакт", "продуктовый менеджер", "product owner")),
    Role("project", "Project Manager",
         ("project manager", "проектный менеджер", "руководитель проекта", "pm ", "delivery manager")),
    Role("business_analyst", "Business Analyst",
         ("business analyst", "би-аналитик", "бизнес-аналитик", "системный аналитик", "system analyst")),
    Role("account_manager", "Account Manager",
         ("account manager", "аккаунт-менеджер", "аккаунт менеджер", "ам ", "client manager", "менеджер по работе с клиент")),
    Role("sales_manager", "Sales Manager",
         ("sales manager", "sales", "продаж", "б2б", "b2b", "менеджер по продажам", "коммерческий")),
    Role("affiliate", "Affiliate / Media Buyer",
         ("affiliate", "media buyer", "медиабайер", "media buy", "арбитраж",
          "webmaster", "вебмастер", "traff", "траф", "cpa")),
    Role("marketing", "Маркетинг",
         ("marketing", "маркетинг", "cmo", "growth", "перформанс", "performance", "seo", "smm", "креативщик")),
    Role("designer", "Дизайнер",
         ("designer", "дизайнер", "ui/ux", "ux/ui", "графическ", "motion design", "иллюстратор")),
    Role("hr", "HR / Рекрутер",
         ("hr ", "hr-", "эчар", "рекрутер", "recruiter", "людьми", "персонал", "тайм-менеджер")),
    Role("finance", "Финансы / Бухгалтерия",
         ("finance", "финанс", "бухгалтер", "accountant", "cfo", "казнач", "аудитор")),
    Role("lawyer", "Юрист / Compliance",
         ("lawyer", "юрист", "legal", "compliance", "комплаенс", "лиценз", "aml", "kyc")),
    Role("fraud", "Fraud / Антифрод",
         ("fraud", "антифрод", "фрод", "chargeback", "чарджбэк", "риски", "risk manager", "риск-менеджер")),
    Role("payments", "Пейменты",
         ("payment", "пеймент", "процессинг", " acquiring", "эквайринг", "psp", "выплаты", "payout")),
    Role("crm", "CRM",
         ("crm", "срм", "retention", "ретенш", "базовый отдел", "key account")),
    Role("customer_support", "Customer Support / Live Chat",
         ("customer support", "live chat", "лайн поддержки", "оператор чата", "поддержки клиент")),
    Role("gamedev", "Game Dev",
         ("gamedev", "game dev", "геймдев", "unity", "unreal", "игров", "casino game", "слот-машин")),
    Role("blockchain", "Blockchain Developer",
         ("blockchain", "блокчейн", "solidity", "web3", "смарт-контракт", "smart contract", "evm")),
    Role("security", "Информационная безопасность",
         ("information security", "информационная безопасность", "иб ", "pentest", "пентест", "security engineer", "SOC")),
    Role("sysadmin", "Системный администратор",
         ("системный администратор", "sysadmin", "сисадмин", "администратор сервер")),
    Role("office_manager", "Офис-менеджер / Ассистент",
         ("office manager", "офис-менеджер", "ассистент", "personal assistant", "помощник руководител")),
    Role("content", "Контент / Копирайтинг",
         ("copywriter", "копирайтер", "контент-менеджер", "контент менеджер", "техрайтер", "technical writer", "редактор")),
)

ROLES_BY_SLUG: dict[str, Role] = {r.slug: r for r in ROLES}

# предкомпилированные регекспы: граница слова, регистр не важен
_ROLE_RES: dict[str, list[tuple[re.Pattern, int]]] = {
    r.slug: [
        (re.compile(rf"(?i)(?<![\w#]){re.escape(k.strip())}(?![\w#])"), w)
        for k, w in (
            [(k, 3) for k in r.keys[:3]] + [(k, 1) for k in r.keys[3:]]
        )
    ]
    for r in ROLES
}


def tag_vacancy_roles(title: str, skills: list[str], description: str) -> list[str]:
    """Какие роли узнаются в вакансии (порядок словаря, максимум 4).

    Первые три ключа роли весят 3 (сильные синонимы должности), остальные 1;
    порог ≥3. Сильный ключ в заголовке сам по себе достаточно, слабые слова
    должны встретиться несколько раз.
    """
    title_l = (title or "").lower()
    skills_l = " ".join(skills or []).lower()
    desc_l = (description or "")[:1500].lower()
    out: list[str] = []
    for slug, patterns in _ROLE_RES.items():
        score = 0
        for rx, weight in patterns:
            if rx.search(title_l):
                score += weight * 2   # попадание в заголовок — самый сильный сигнал
            if rx.search(skills_l):
                score += weight
            if rx.search(desc_l):
                score += weight
            if score >= 6:
                break
        if score >= 3:
            out.append(slug)
            if len(out) >= 4:
                break
    return out


def match_candidate(
    cand_roles: list[str],
    cand_levels: list[str],
    want_all: bool,
    vac_roles: list[str],
    vac_grade: str,
) -> bool:
    """Подходит ли вакансия кандидату.

    want_all — кандидат хочет видеть всё; иначе нужна общая роль. Грейд:
    если у вакансии он определён и кандидат выбрал уровни — нужен пересекаемый
    диапазон: считаем c_level > lead > senior > middle > junior > intern,
    пересечение = совпадение ИЛИ соседний уровень (senior-вакансия видна
    middle+senior+lead — рынок редко маркируется точно).
    """
    if want_all:
        return True
    if not cand_roles or not set(cand_roles) & set(vac_roles or []):
        return False
    if not vac_grade or not cand_levels:
        return True  # грейд неизвестен — не отсекаем
    order = ["intern", "junior", "middle", "senior", "lead", "c_level"]
    pos = {g: i for i, g in enumerate(order)}
    vi = pos.get(vac_grade)
    if vi is None:
        return True
    for lv in cand_levels:
        ci = pos.get(lv)
        if ci is None:
            continue
        if abs(ci - vi) <= 1:
            return True
    return False
