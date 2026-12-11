"""Словарь ролей (профессий) + теггинг вакансий + матчинг кандидат ↔ вакансия.

Роль = слаг + человекочитаемое название + два набора ключевых слов (RU/EN):
strong — названия должностей и однозначные термины, weak — технологии и
общие слова. Ключ: `*` = любые букв/цифры (словоформы), пробел = пробел или
дефис, регистр не важен, ключ не матчится внутри более длинного слова.

Теггинг (баллы, порог ≥3): решают заголовок и навыки — strong:
заголовок +6, навыки +3; weak: заголовок +3, навыки +1. Описание —
только контекст: суммарно не больше +2 на роль (strong-ключ +2, weak
+1, первые 600 символов) и само по себе тег поставить не может —
упоминание compliance/HR/java в тексте Python-вакансии роль больше
не создаёт. Каждый ключ в каждом поле считается один раз; результат —
топ-4 ролей по убыванию баллов.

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
         strong=("backend", "back end", "бэкенд", "бэкэнд"),
         # v1.8 T4: kotlin — прежде всего серверный язык; из weak мобильной
         # роли убран: «Senior Backend (Kotlin)» больше не даёт mobile
         weak=("kotlin",)),
    Role("fullstack", "Fullstack Developer",
         strong=("fullstack", "full stack", "фулстек", "фулстак")),
    Role("mobile", "Mobile Developer",
         strong=("mobile", "мобильн*", "ios", "android", "андроид"),
         # v1.8 T4: kotlin убран из weak — см. backend
         weak=("flutter", "react native", "swift")),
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
    Role("data_engineer", "Data Engineer",
         strong=("data engineer", "дата инженер", "data engineering"),
         weak=("etl", "elt", "airflow", "spark", "hadoop", "dbt",
               "snowflake", "databricks")),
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
    Role("teamlead", "Team Lead / Тимлид",
         strong=("team lead", "teamlead", "tech lead", "тимлид", "техлид"),
         weak=("лид команд*",)),
    # v1.8 T4: руководители и C-Level — раньше «Chief Executive Officer»
    # оставался без роли и не мог пройти модерацию при MOD_REQUIRE_ROLES
    Role("management", "Руководитель / C-Level",
         strong=("ceo", "coo", "cto", "head of", "директор*",
                 "руководитель отдела", "chief executive officer"),
         weak=("founder", "сооснователь")),
    Role("business_analyst", "Business Analyst",
         strong=("business analyst", "bi аналитик", "би аналитик",
                 "бизнес аналитик", "системный аналитик", "system analyst")),
    # v1.8 T4: продуктовые аналитики — отдельная роль
    Role("product_analyst", "Product Analyst",
         strong=("product analyst", "продуктовый аналитик",
                 "аналитик продукта")),
    Role("account_manager", "Account Manager",
         strong=("account manager", "аккаунт менеджер", "client manager",
                 "менеджер по работе с клиент*"),
         weak=("ам",)),
    Role("vip", "VIP Manager",
         strong=("vip manager", "vip менеджер", "вип менеджер"),
         weak=("vip", "вип")),
    Role("sales_manager", "Sales Manager",
         # v2.0 T3: +bizdev/business development/менеджер по развитию бизнеса
         # (v1.6: +продавец*)
         strong=("sales manager", "sales", "продаж*", "продавец*",
                 "менеджер по продажам",
                 "bizdev", "biz dev", "business development",
                 "менеджер по развитию бизнеса"),
         weak=("б2б", "b2b", "коммерческ*")),
    Role("affiliate", "Affiliate / Media Buyer",
         # v2.0 T3: +partner manager/партнёрск(ий/ез) менеджер — «affiliate»
         # уже был в strong с самого начала, не дублируем
         strong=("affiliate", "media buyer", "медиабайер*",
                 "partner manager", "партнёрск* менеджер*",
                 "партнерск* менеджер*"),
         weak=("media buy", "арбитраж*", "webmaster", "вебмастер", "traff*",
               "траф*", "cpa")),
    # v1.8 T4: привлечение игроков — отдельная ниша iGaming
    Role("player_acquisition", "Привлечение игроков / Acquisition",
         strong=("привлечени* игроков", "player acquisition",
                 "user acquisition", "ua manager"),
         weak=("привлечени* трафик*",)),
    Role("marketing", "Маркетинг",
         strong=("marketing", "маркетинг", "cmo", "seo", "smm"),
         weak=("growth", "перформанс", "performance", "креативщик")),
    Role("community", "Community Manager",
         strong=("community manager", "комьюнити", "community"),
         weak=("сообществ*",)),
    Role("designer", "Дизайнер",
         strong=("designer", "дизайнер*", "иллюстратор"),
         weak=("ui/ux", "ux/ui", "графическ*", "motion design")),
    # v1.8 T4: видео и монтаж — отдельная роль (motion designer — здесь,
    # у дизайнера он больше не матчится из-за границы слова после design)
    Role("video", "Видео / Монтаж",
         strong=("video editor", "видеомонтаж*", "монтажер", "монтажёр",
                 "motion designer", "моушн дизайнер"),
         weak=("видеограф", "videographer")),
    Role("hr", "HR / Рекрутер",
         strong=("hr", "эчар*", "рекрутер*", "recruiter"),
         weak=("людьми", "персонал", "тайм менеджер")),
    Role("finance", "Финансы / Бухгалтерия",
         # v2.0 T3: одиночный «аудитор*» убран (аудиторы бывают любых
         # ведомств): финансы берут только финансовых и внутренних;
         # английское «auditor» понижено до weak
         strong=("finance", "финанс*", "бухгалтер*", "accountant", "cfo",
                 "аудитор* финанс*", "внутренний аудитор", "казнач*"),
         weak=("auditor",)),
    Role("trader", "Трейдер",
         strong=("trader", "трейдер*"),
         weak=("trading", "трейдинг", "market maker", "маркет мейкер",
               "liquidity", "ликвидность", "бирж*")),
    Role("lawyer", "Юрист / Compliance",
         strong=("lawyer", "юрист*", "legal", "compliance", "комплаенс"),
         weak=("лиценз*", "aml", "kyc")),
    Role("fraud", "Fraud / Антифрод",
         # v2.0 T3: +risk analyst/риск-аналитик; «риск менеджер» получил
         # словоформы (*), добавлен дефисный «риск-менеджер*»
         strong=("fraud", "антифрод*", "фрод", "chargeback", "чарджбэк",
                 "risk manager", "risk analyst", "риск-аналитик*",
                 "риск менеджер*", "риск-менеджер*"),
         weak=("риски",)),
    Role("payments", "Пейменты",
         strong=("payment*", "пеймент*", "процессинг", "эквайринг", "payout"),
         weak=("acquiring", "psp", "выплат*")),
    Role("crm", "CRM",
         strong=("crm", "срм"),
         weak=("retention", "ретенш*", "базовый отдел", "key account")),
    Role("customer_support", "Customer Support / Live Chat",
         # v2.0 T3: +саппорт*/оператор поддержки/support agent/operator;
         # «live chat» переехал из weak в strong
         strong=("customer support", "оператор чата", "оператор поддержки",
                 "поддержки клиент*", "саппорт*", "support agent",
                 "support operator", "live chat"),
         weak=("лайн поддержки",)),
    # v1.8 T4: customer success — удержание, не поддержка
    Role("customer_success", "Customer Success",
         strong=("customer success", "успех клиентов", "саксес менеджер")),
    Role("gamedev", "Game Dev",
         # v2.0 T3: +слоты/game developer/разработчик игр/unity developer;
         # «геймдев» получил словоформы (*)
         strong=("gamedev", "game dev", "геймдев*",
                 "slot developer", "slot game", "game developer",
                 "разработчик игр*", "unity developer"),
         weak=("unity", "unreal", "игров*", "casino game", "слот машин*")),
    # v2.0 T3: новая роль в конце блока iGaming — дилеры/крупье live-казино
    Role("live_casino", "Live Casino / Дилер",
         strong=("dealer", "дилер*", "крупье", "live casino", "live-casino",
                 "game presenter", "shuffler")),
    Role("blockchain", "Blockchain Developer",
         strong=("blockchain", "блокчейн", "solidity", "web3", "смарт контракт",
                 "smart contract"),
         weak=("evm",)),
    Role("security", "Информационная безопасность",
         # v2.0 T3: аудит смарт-контрактов — это ИБ, а не финансы
         strong=("information security", "информационная безопасность",
                 "security engineer", "pentest", "пентест*",
                 "аудитор смарт*", "smart contract audit*", "аудит смарт*"),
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
    # v1.8 T4: продюсер — отдельная роль
    Role("producer", "Продюсер / Producer",
         strong=("producer", "продюсер*")),
    # -------- блок технологий (v1.8 T4: + nodejs / rust / scala) --------
    Role("nodejs", "Node.js Developer",
         strong=("node.js", "nodejs", "node js", "nestjs", "express.js"),
         weak=("typescript",)),
    Role("rust", "Rust Developer",
         strong=("rust", "раст разработчик*")),
    Role("scala", "Scala Developer",
         strong=("scala", "скала разработчик*")),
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

# v1.4: форматы работы. FORMAT_SLUGS переводит значение парсера/визарда
# (work_format вакансии) в слаг фильтра кандидата; FORMAT_TITLES — кнопки
# и подпись в настройках. Пустой список у кандидата = любой формат.
FORMAT_SLUGS = {"Remote": "remote", "Global Remote": "remote",
                "Hybrid": "hybrid", "Onsite": "onsite"}
FORMAT_TITLES = {"remote": "🏠 Удалёнка", "hybrid": "🔀 Гибрид", "onsite": "🏢 Офис"}

# баллы теггинга: решают заголовок и навыки; описание — только контекст
# (суммарно не больше _DESC_CAP, само по себе тег поставить не может)
_STRONG_TITLE, _STRONG_SKILLS = 6, 3
_WEAK_TITLE, _WEAK_SKILLS = 3, 1
_DESC_STRONG, _DESC_WEAK = 2, 1
_DESC_CAP = 2
_THRESHOLD = 3         # порог тега
_DESC_LEN = 600         # описание учитывается только в начале
_MAX_ROLES = 4

# v2.0 T3: ключи, которыми ОТЛИЧАЕТСЯ техподдержка от саппорта клиентов:
# если их нет в тексте, «support» рядом с «customer_support» — почти
# всегда один и тот же саппорт, тег «support» снимается как дубль
_SUPPORT_IT_KEYS = ("техподдерж", "helpdesk", "it support", "sysadmin",
                     "тех.поддерж")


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

    Решают заголовок и навыки: strong — заголовок +6, навыки +3;
    weak — заголовок +3, навыки +1. Описание (первые 600 символов) —
    только контекст: strong-ключ +2, weak +1, суммарно не больше +2 на
    роль — само по себе тег поставить не может (упоминание java/compliance
    в теле вакансии роль больше не создаёт). Каждый ключ в каждом поле
    считается один раз; тег ставится при балле ≥3.
    """
    title_l = (title or "").lower()
    skills_l = " ".join(skills or []).lower()
    desc_l = (description or "")[:_DESC_LEN].lower()
    scored: list[tuple[int, int, str]] = []
    for n, role in enumerate(ROLES):
        strong_res, weak_res = _COMPILED[role.slug]
        score = 0
        for rx in strong_res:
            if rx.search(title_l):
                score += _STRONG_TITLE
            if rx.search(skills_l):
                score += _STRONG_SKILLS
        for rx in weak_res:
            if rx.search(title_l):
                score += _WEAK_TITLE
            if rx.search(skills_l):
                score += _WEAK_SKILLS
        desc_pts = 0
        for rx in strong_res:
            if rx.search(desc_l):
                desc_pts += _DESC_STRONG
        for rx in weak_res:
            if rx.search(desc_l):
                desc_pts += _DESC_WEAK
        score += min(desc_pts, _DESC_CAP)
        if score >= _THRESHOLD:
            # сортировка по баллам по убыванию; при равенстве — порядок словаря
            scored.append((-score, n, role.slug))
    scored.sort()
    result = [slug for _s, _n, slug in scored[:_MAX_ROLES]]
    # v2.0 T3: дедуп тегов — «support» + «customer_support» без ИТ-ключей
    # (техподдерж*/helpdesk/it support/sysadmin/тех.поддерж*) — это один
    # и тот же саппорт: снимаем «support», если ключей нет в тексте
    if "support" in result and "customer_support" in result:
        hay = f"{title_l}\n{skills_l}\n{(description or '').lower()}"
        if not any(k in hay for k in _SUPPORT_IT_KEYS):
            result.remove("support")
    return result


def match_candidate(
    cand_roles: list[str],
    cand_levels: list[str],
    want_all: bool,
    vac_roles: list[str],
    vac_grade: str,
    *,
    cand_formats: list[str] | None = None,
    only_with_salary: bool = False,
    vac_format: str = "",
    vac_salary: str = "",
    geo_mode: str = "any",
    cand_country: str = "",
    vac_location: str = "",
) -> bool:
    """Подходит ли вакансия кандидату.

    want_all — кандидат хочет видеть всё; иначе нужна общая роль. Грейд:
    если у вакансии он определён и кандидат выбрал уровни — нужен пересекаемый
    диапазон: считаем c_level > lead > senior > middle > junior > intern,
    пересечение = совпадение ИЛИ соседний уровень (senior-вакансия видна
    middle+senior+lead — рынок редко маркируется точно).

    v1.4: формат и зарплата — ПЕРВЫЕ проверки, действуют даже при
    want_all=True (это явный выбор пользователя, а не расширение выдачи).
    Формат вакансии неизвестен (пустой) — не отсекаем, как и с грейдом.

    v2.2 T7: гео-фильтр — сразу после формата и зарплаты, до want_all.
    При geo_mode="country_remote" и известной стране анкеты вакансия
    без удалённого формата, в локации которой указана ДРУГАЯ страна,
    не подходит: «Кипр» не летит кандидату из Казахстана. Локация
    неизвестна или страна в ней не определена — НЕ отсекаем (как и
    с форматом/грейдом).
    """
    # v1.4: фильтр формата — до want_all и ролей
    if cand_formats:
        vac_fmt = FORMAT_SLUGS.get(vac_format or "")
        if vac_fmt is not None and vac_fmt not in cand_formats:
            return False
    # v1.4: «только с зарплатой» — пустая/пробельная зарплата отсекается
    if only_with_salary and not (vac_salary or "").strip():
        return False
    # v2.2 T7: гео-фильтр — до want_all (явный выбор пользователя)
    if geo_mode == "country_remote" and cand_country:
        from .geo import countries_in
        if FORMAT_SLUGS.get(vac_format or "") != "remote":
            found = countries_in(vac_location or "")
            if found and cand_country not in found:
                return False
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
