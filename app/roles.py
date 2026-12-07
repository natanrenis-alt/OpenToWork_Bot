"""Словарь ролей (профессий) + теггинг вакансий + матчинг кандидат ↔ вакансия.

Роль = слаг + человекочитаемое название + два набора ключевых слов (RU/EN):
strong — названия должностей и однозначные термины, weak — технологии и
общие слова. Ключ: `*` = любые букв/цифры (словоформы), пробел = пробел или
дефис, регистр не важен, ключ не матчится внутри более длинного слова.

Теггинг (баллы, порог ≥3): strong — заголовок +6, навыки +3, первые 600
символов описания +3; weak — заголовок +2, навыки +1, первые 1500 символов
описания +1 (суммарно weak не больше 4). Каждый ключ в каждом поле
считывается один раз; результат — топ-4 ролей по убыванию баллов.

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
    strong: tuple[str, ...] = ()   # должности и однозначные термины
    weak: tuple[str, ...] = ()     # технологии и общие слова


ROLES: tuple[Role, ...] = (
    Role("python", "Python Developer",
         strong=("python", "пайтон", "django", "fastapi", "flask")),
    Role("frontend", "Frontend Developer",
         strong=("frontend", "front end", "фронтенд", "react", "vue", "angular",
                 "верстальщик"),
         weak=("вёрстк*",)),
    Role("backend", "Backend Developer",
         strong=("backend", "back end", "бэкенд", "бэкэнд")),
    Role("fullstack", "Fullstack Developer",
         strong=("fullstack", "full stack", "фулстек", "фулстак")),
    Role("mobile", "Mobile Developer",
         strong=("mobile", "мобильн*", "ios", "android", "андроид"),
         weak=("flutter", "react native", "swift", "kotlin")),
    Role("qa", "QA / Тестировщик",
         strong=("qa", "тестировщик*", "aqa", "automation qa",
                 "quality assurance", "sdet")),
    Role("devops", "DevOps / SRE",
         strong=("devops", "sre", "kubernetes", "k8s", "terraform", "терраформ*",
                 "sysadmin"),
         weak=("админ linux",)),
    Role("data_analyst", "Data Analyst",
         strong=("data analyst", "аналитик данных", "bi analyst", "bi аналитик",
                 "sql analyst"),
         weak=("dashboard", "дашборд")),
    Role("data_science", "Data Science / ML",
         strong=("data scientist", "machine learning", "ml engineer",
                 "data science"),
         weak=("машинное обучение", "нейросет*", "llm")),
    Role("support", "Техподдержка / Support",
         strong=("support", "техподдер*", "тех.поддержк*", "helpdesk",
                 "линия поддержки"),
         weak=("ligne support",)),
    Role("product", "Product Manager",
         strong=("product manager", "продакт", "продуктовый менеджер",
                 "product owner")),
    Role("project", "Project Manager",
         strong=("project manager", "проектный менеджер", "руководитель проекта",
                 "delivery manager"),
         weak=("pm",)),
    Role("business_analyst", "Business Analyst",
         strong=("business analyst", "bi аналитик", "би аналитик",
                 "бизнес аналитик", "системный аналитик", "system analyst")),
    Role("account_manager", "Account Manager",
         strong=("account manager", "аккаунт менеджер", "client manager",
                 "менеджер по работе с клиент*"),
         weak=("ам",)),
    Role("sales_manager", "Sales Manager",
         strong=("sales manager", "sales", "продаж*", "менеджер по продажам"),
         weak=("б2б", "b2b", "коммерческ*")),
    Role("affiliate", "Affiliate / Media Buyer",
         strong=("affiliate", "media buyer", "медиабайер*"),
         weak=("media buy", "арбитраж*", "webmaster", "вебмастер", "traff*",
               "траф*", "cpa")),
    Role("marketing", "Маркетинг",
         strong=("marketing", "маркетинг", "cmo"),
         weak=("growth", "перформанс", "performance", "seo", "smm",
               "креативщик")),
    Role("designer", "Дизайнер",
         strong=("designer", "дизайнер*", "иллюстратор"),
         weak=("ui/ux", "ux/ui", "графическ*", "motion design")),
    Role("hr", "HR / Рекрутер",
         strong=("hr", "эчар*", "рекрутер*", "recruiter"),
         weak=("людьми", "персонал", "тайм менеджер")),
    Role("finance", "Финансы / Бухгалтерия",
         strong=("finance", "финанс*", "бухгалтер*", "accountant", "cfo",
                 "аудитор*", "казнач*")),
    Role("lawyer", "Юрист / Compliance",
         strong=("lawyer", "юрист*", "legal", "compliance", "комплаенс"),
         weak=("лиценз*", "aml", "kyc")),
    Role("fraud", "Fraud / Антифрод",
         strong=("fraud", "антифрод*", "фрод", "chargeback", "чарджбэк",
                 "risk manager", "риск менеджер"),
         weak=("риски",)),
    Role("payments", "Пейменты",
         strong=("payment*", "пеймент*", "процессинг", "эквайринг", "payout"),
         weak=("acquiring", "psp", "выплат*")),
    Role("crm", "CRM",
         strong=("crm", "срм"),
         weak=("retention", "ретенш*", "базовый отдел", "key account")),
    Role("customer_support", "Customer Support / Live Chat",
         strong=("customer support", "оператор чата", "поддержки клиент*"),
         weak=("live chat", "лайн поддержки")),
    Role("gamedev", "Game Dev",
         strong=("gamedev", "game dev", "геймдев"),
         weak=("unity", "unreal", "игров*", "casino game", "слот машин*")),
    Role("blockchain", "Blockchain Developer",
         strong=("blockchain", "блокчейн", "solidity", "web3", "смарт контракт",
                 "smart contract"),
         weak=("evm",)),
    Role("security", "Информационная безопасность",
         strong=("information security", "информационная безопасность",
                 "security engineer", "pentest", "пентест*"),
         weak=("иб", "soc")),
    Role("sysadmin", "Системный администратор",
         strong=("системный администратор", "sysadmin", "сисадмин*",
                 "администратор сервер*")),
    Role("office_manager", "Офис-менеджер / Ассистент",
         strong=("office manager", "офис менеджер", "personal assistant",
                 "помощник руководител*"),
         weak=("ассистент*",)),
    Role("content", "Контент / Копирайтинг",
         strong=("copywriter", "копирайтер*", "контент менеджер", "техрайтер*",
                 "technical writer"),
         weak=("редактор*",)),
    Role("java", "Java Developer",
         strong=("java", "джава", "spring")),
    Role("php", "PHP Developer",
         strong=("php", "пхп", "laravel", "symfony")),
    Role("golang", "Go Developer",
         strong=("golang", "go developer", "go engineer", "go разработчик",
                 "go backend", "разработчик* на go")),
    Role("dotnet", ".NET / C# Developer",
         strong=(".net", "dotnet", "c#", "asp.net")),
    Role("cpp", "C++ Developer",
         strong=("c++", "cpp")),
    Role("ruby", "Ruby Developer",
         strong=("ruby", "rails")),
    Role("onec", "1С Developer",
         strong=("1с", "1c")),
)

ROLES_BY_SLUG: dict[str, Role] = {r.slug: r for r in ROLES}

# баллы теггинга
_STRONG_TITLE, _STRONG_SKILLS, _STRONG_DESC = 6, 3, 3
_WEAK_TITLE, _WEAK_SKILLS, _WEAK_DESC = 2, 1, 1
_WEAK_CAP = 4          # суммарный вклад слабых ключей не больше 4
_THRESHOLD = 3         # порог тега
_STRONG_DESC_LEN = 600  # описание учитывается только в начале
_WEAK_DESC_LEN = 1500
_MAX_ROLES = 4


def _key_re(key: str) -> re.Pattern:
    """Ключ → регекспа: `*` → \\w*, пробел → [\\s\\-]+, границы слова."""
    k = key.strip().lower()
    body = "".join(
        r"\w*" if ch == "*" else r"[\s\-]+" if ch == " " else re.escape(ch)
        for ch in k)
    tail = "" if k.endswith("*") else r"(?![\w#])"
    return re.compile(r"(?<![\w#])" + body + tail)


# предкомпилированные регекспы по ролям: (strong, weak)
_COMPILED: dict[str, tuple[tuple[re.Pattern, ...], tuple[re.Pattern, ...]]] = {
    r.slug: (
        tuple(_key_re(k) for k in r.strong),
        tuple(_key_re(k) for k in r.weak),
    )
    for r in ROLES
}


def tag_vacancy_roles(title: str, skills: list[str], description: str) -> list[str]:
    """Какие роли узнаются в вакансии: топ-4 по убыванию баллов.

    Strong-ключ: заголовок +6, навыки +3, первые 600 символов описания +3.
    Weak-ключ: заголовок +2, навыки +1, первые 1500 символов описания +1;
    вклад слабых ключей суммарно не больше 4. Каждый ключ в каждом поле
    считается один раз; тег ставится при балле ≥3.
    """
    title_l = (title or "").lower()
    skills_l = " ".join(skills or []).lower()
    desc = (description or "")
    desc_s = desc[:_STRONG_DESC_LEN].lower()
    desc_w = desc[:_WEAK_DESC_LEN].lower()
    scored: list[tuple[int, int, str]] = []
    for n, role in enumerate(ROLES):
        strong_res, weak_res = _COMPILED[role.slug]
        score = 0
        for rx in strong_res:
            if rx.search(title_l):
                score += _STRONG_TITLE
            if rx.search(skills_l):
                score += _STRONG_SKILLS
            if rx.search(desc_s):
                score += _STRONG_DESC
        weak_pts = 0
        for rx in weak_res:
            if rx.search(title_l):
                weak_pts += _WEAK_TITLE
            if rx.search(skills_l):
                weak_pts += _WEAK_SKILLS
            if rx.search(desc_w):
                weak_pts += _WEAK_DESC
        score += min(weak_pts, _WEAK_CAP)
        if score >= _THRESHOLD:
            # сортировка по баллам по убыванию; при равенстве — порядок словаря
            scored.append((-score, n, role.slug))
    scored.sort()
    return [slug for _s, _n, slug in scored[:_MAX_ROLES]]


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
