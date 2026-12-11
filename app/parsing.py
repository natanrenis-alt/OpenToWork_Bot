"""Парсинг вакансий: модели, контакты, зарплаты, грейды, заголовки.

Портировано из проекта А (hirify-bot) и адаптировано: HTML-страницы hirify
не парсим (воркер ходит по JSON API), зато оставлен весь конвейер разбора
СВОБОДНОГО текста постов ТГ-каналов — он же используется для вакансий,
которые рекрутеры пишут руками.
"""
from __future__ import annotations

import hashlib
import re
import zlib
from dataclasses import dataclass, field

# ------------------------------------------------------------------ модели


@dataclass
class TGContact:
    """Один Telegram-контакт из вакансии."""

    kind: str          # 'username' | 'user_id' | 'channel'
    value: str
    display: str
    url: str
    source: str = "body"    # contacts|body|mention|reveal

    @property
    def is_personal(self) -> bool:
        return self.kind in ("username", "user_id")


@dataclass
class ParsedVacancy:
    """Результат разбора вакансии из любого источника (общий для воркера и UI)."""

    source: str = ""              # channel:<name> | hirify | recruiter
    external_id: str = ""         # дедуп: 'tg:<channel>/<post_id>', 'hirify:<job_id>', 'manual:<hash>'
    title: str = ""
    company: str = ""
    salary: str = ""
    work_format: str = ""
    employment: str = ""
    grade: str = ""               # intern|junior|middle|senior|lead|c_level|""
    location: str = ""
    description: str = ""
    skills: list[str] = field(default_factory=list)
    contacts: list[TGContact] = field(default_factory=list)
    url: str = ""
    posted_at_iso: str = ""       # дата публикации источника (ISO или '')

    @property
    def primary_contact(self) -> TGContact | None:
        """Основной контакт: сначала личные, затем пост в канале."""
        def _pick(pool: list[TGContact]) -> TGContact | None:
            for pref in ("contacts", "body", "reveal", "mention"):
                for c in pool:
                    if c.source == pref:
                        return c
            return pool[0] if pool else None

        personal = [c for c in self.contacts if c.is_personal]
        if personal:
            return _pick(personal)
        chans = [c for c in self.contacts if c.kind == "channel"]
        return _pick(chans)

    @property
    def has_direct_contact(self) -> bool:
        return any(c.is_personal or c.kind == "channel" for c in self.contacts)


# ------------------------------------------------------------------ регекспы

# t.me/<username> — личный юзернейм (без хвоста пути)
TELEGRAM_LINK_RE = re.compile(
    r"""(?:https?://)?(?:t\.me|telegram\.me)/([a-zA-Z][a-zA-Z0-9_]{2,31})(/[^"'\s<>]*)?""",
    re.IGNORECASE)
TG_RESOLVE_RE = re.compile(r"""tg://resolve\?domain=([a-zA-Z][a-zA-Z0-9_]{2,31})""", re.IGNORECASE)
TG_USER_RE = re.compile(r"""tg://user\?id=(\d{4,12})""")
MENTION_RE = re.compile(r"""(?<![\w@])@([a-zA-Z][a-zA-Z0-9_]{3,31})\b""")

# Служебные пути t.me — это не личные контакты
TG_SERVICE_PATHS = {
    "s", "share", "joinchat", "login", "addstickers", "addtheme", "addemoji",
    "proxy", "socks", "setlanguage", "premium", "giftcode", "boost", "deep",
    "iv", "faq", "apps", "addlist", "createnewtopic", "map", "wallet",
}
# Слова, похожие на аннотации кода — вырезаем, чтобы не ловить мусор
MENTION_BLOCKLIST = {
    "media", "keyframes", "import", "export", "param", "params", "return",
    "deprecated", "override", "function", "interface", "extends", "implements",
    "suppresswarnings", "property", "setter", "getter", "example", "see",
    "since", "author", "version", "link", "exception", "throws", "test",
    "usage", "dataclass", "instance", "staticmethod", "classmethod", "component",
    "service", "repository", "entity", "wrapper", "builder", "handler",
    "inject", "autowired", "component_scan", "configuration", "controller",
    "everyone", "here", "channel", "admin", "support", "moderator",
}
# промо-юзернеймы самого hirify — не рекрутеры
HIRIFY_USERNAMES = {
    "hirify", "hirify_jobs", "hirifybot", "hirify_support_bot",
    "hirify_support", "hirify_global", "hirifyme_bot", "hirify_me",
}

# ------------------------------------------------------------------ формат работы

# Границы слова для русских токенов: «офис» внутри «офисный» не считается.
_WB = r"(?<![\wа-яё])"
_WB_END = r"(?![\wа-яё])"

FORMAT_TOKENS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?i)global\s+remote"), "Global Remote"),
    (re.compile(r"(?i)\bremote\b"), "Remote"),
    (re.compile(rf"(?i){_WB}(?:удал[её]н\w*|дистанц\w*){_WB_END}"), "Remote"),
    (re.compile(r"(?i)work\s+from\s+home"), "Remote"),
    (re.compile(rf"(?i){_WB}из\s+дома{_WB_END}"), "Remote"),
    (re.compile(r"(?i)\bhybrid\b"), "Hybrid"),
    (re.compile(rf"(?i){_WB}гибрид\w*"), "Hybrid"),
    (re.compile(r"(?i)\b(?:onsite|on-site|in-office)\b"), "Onsite"),
    # «офис» — формат работы, но «офис-менеджер/администратор/ассистент» —
    # должность: после слова не должно идти этих продолжений
    (re.compile(
        rf"(?i){_WB}офис(?:е|а|у|ом|ах|ми)?{_WB_END}"
        rf"(?![\s-]*(?:менеджер|администратор|ассистент)\w*)"), "Onsite"),
]


def detect_work_format(page_text: str) -> str:
    """Канонический формат работы по началу текста (первые 1500 символов).

    Собираем ВСЕ найденные категории и выбираем по приоритету:
    гибрид > офис+удалка (это гибрид) > глобальная удалёнка > удалёнка >
    офис > ничего.
    """
    head = (page_text or "")[:1500]
    found: set[str] = set()
    for rx, canonical in FORMAT_TOKENS:
        if rx.search(head):
            found.add(canonical)
    if "Hybrid" in found:
        return "Hybrid"
    if {"Remote", "Onsite"} <= found:
        return "Hybrid"
    if "Global Remote" in found:
        return "Global Remote"
    if "Remote" in found:
        return "Remote"
    if "Onsite" in found:
        return "Onsite"
    return ""



# ------------------------------------------------------------------ локация
# v2.1 T8: словарь городов/стран для detect_location. Границы
# (?<![\wа-яё])…(?![\wа-яё]) и re.I; регулярки со склонениями и
# латиницей. «Московская» не матчится шаблоном москв(?:а|е|у|ы|ой),
# «грузовик» — шаблоном грузи\w* (после «груз» идёт «о», не «и»).
def _loc_re(body: str) -> re.Pattern:
    return re.compile(rf"(?<![\wа-яё])(?:{body})(?![\wа-яё])", re.I)


_LOCATIONS: tuple[tuple[str, re.Pattern], ...] = (
    ("Лимасол", _loc_re(r"лимасол\w*|limassol")),
    ("Кипр", _loc_re(r"кипр\w*|cyprus")),
    ("Никосия", _loc_re(r"никоси\w*|nicosia")),
    ("Мальта", _loc_re(r"мальт\w*|malta")),
    ("Тбилиси", _loc_re(r"тбилиси|tbilisi")),
    ("Батуми", _loc_re(r"батуми|batumi")),
    ("Грузия", _loc_re(r"грузи\w*|georgia")),
    ("Дубай", _loc_re(r"дуба\w*|dubai")),
    ("ОАЭ", _loc_re(r"оаэ|uae")),
    ("Белград", _loc_re(r"белград\w*|belgrade")),
    ("Сербия", _loc_re(r"серб\w*|serbia")),
    ("Варшава", _loc_re(r"варшав\w*|warsaw")),
    ("Польша", _loc_re(r"польш\w*|poland")),
    ("Прага", _loc_re(r"праг\w*|prague")),
    ("Будапешт", _loc_re(r"будапешт\w*|budapest")),
    ("Киев", _loc_re(r"киев\w*|kyiv|kiev")),
    ("Минск", _loc_re(r"минск\w*|minsk")),
    ("Ереван", _loc_re(r"ереван\w*|yerevan")),
    ("Армения", _loc_re(r"армени\w*|armenia")),
    ("Алматы", _loc_re(r"алмат\w*|almaty")),
    ("Астана", _loc_re(r"астан\w*|astana")),
    ("Ташкент", _loc_re(r"ташкент\w*|tashkent")),
    ("Баку", _loc_re(r"баку|baku")),
    ("Стамбул", _loc_re(r"стамбул\w*|istanbul")),
    ("Турция", _loc_re(r"турц\w*|turkey")),
    ("Лиссабон", _loc_re(r"лиссабон\w*|lisbon")),
    ("Барселона", _loc_re(r"барселон\w*|barcelona")),
    ("Берлин", _loc_re(r"берлин\w*|berlin")),
    ("Лондон", _loc_re(r"лондон\w*|london")),
    ("Амстердам", _loc_re(r"амстердам\w*|amsterdam")),
    ("Рига", _loc_re(r"риг\w*|riga")),
    ("Таллин", _loc_re(r"таллин\w*|tallinn")),
    ("Вильнюс", _loc_re(r"вильнюс\w*|vilnius")),
    ("Бухарест", _loc_re(r"бухарест\w*|bucharest")),
    ("Таиланд", _loc_re(r"та[ий]ланд\w*|thailand")),
    ("Москва", _loc_re(r"москв(?:а|е|у|ы|ой)|moscow")),
    ("Санкт-Петербург", _loc_re(
        r"санкт-петербург\w*|(?:спб|питер\w*|saint-petersburg|st\.?\s*petersburg)")),
)

# маркер, рядом с которым (<=40 символов) вхождение «уверенное»
_LOCATION_MARKER_RE = re.compile(
    r"(?i)(?:офис\w*|локаци\w*|location|город\w*|г\.|"
    r"релокац\w+\s+(?:в|на)|relocation\s+to|office\s+in|"
    r"based\s+in|находимся\s+в)")

# «уверенно» для всего текста: явная релокация в посте
_RELOCATE_RE = re.compile(r"релокац|relocat", re.I)

_MARKER_GAP = 40


def _near_marker(text: str, pos: int) -> bool:
    """Вхождение на позиции pos стоит в пределах 40 символов после маркера."""
    for m in _LOCATION_MARKER_RE.finditer(text):
        if m.end() <= pos <= m.end() + _MARKER_GAP:
            return True
    return False


def _first_line_span(text: str) -> tuple[int, int]:
    """Границы первой непустой строки в исходном тексте (start, end)."""
    pos = 0
    for line in text.splitlines():
        if line.strip():
            stripped = line.lstrip()
            start = pos + (len(line) - len(stripped))
            return start, start + len(stripped.rstrip())
        pos += len(line) + 1
    return -1, -1


def detect_location(text: str, *, work_format: str = "") -> str:
    """v2.1 T8: локация вакансии из свободного текста.

    Vacancy.location почти всегда пуст, если в посте нет метки
    «Локация:». Ищем вхождения словаря _LOCATIONS и оставляем
    «уверенные»:
      · вхождение в пределах 40 символов после маркера (офис/локация/
        город/г./релокация в/office in/based в/находимся в), ИЛИ
      · вхождение в первой непустой строке текста, ИЛИ
      · формат работы Onsite/Hybrid или в тексте есть релокац/relocat.
    Возвращаем до 2 РАЗНЫХ канонических имён в порядке появления, через
    « / ». Нет уверенных — пустая строка (карточка не покажет «Локация»).
    """
    if not text:
        return ""
    confident_all = (work_format in ("Onsite", "Hybrid")
                     or _RELOCATE_RE.search(text) is not None)
    first_start, first_end = _first_line_span(text)
    found: list[tuple[str, int]] = []
    for canon, rx in _LOCATIONS:
        for m in rx.finditer(text):
            p = m.start()
            if (confident_all or _near_marker(text, p)
                    or first_start <= p < first_end):
                found.append((canon, p))
    names: list[str] = []
    for canon, _pos in sorted(found, key=lambda x: x[1]):
        if canon not in names:
            names.append(canon)
        if len(names) == 2:
            break
    return " / ".join(names)


# ------------------------------------------------------------------ грейды

# Порядок важен: ищем с вершины карьерной лестницы вниз. Третий элемент
# кортежа — title_only: токен учитывается ТОЛЬКО в заголовке (руководитель
# в теле — обычно «подчиняетесь руководителю», а не грейд вакансии).
GRADE_TOKENS: list[tuple[re.Pattern, str, bool]] = [
    (re.compile(r"(?i)\b(?:c[-\s]?(?:eo|to|fo|oo|mo|ho|level)|chief(?:\s+\w+)?"
                r"|(?:ceo|cto|cfo|coo|cmo|cho)\b)"), "c_level", False),
    (re.compile(r"(?i)\bhead\s+of\b"), "lead", False),
    (re.compile(rf"(?i){_WB}(?:руководител\w+|директор\w*)"), "lead", True),
    # lead-менеджер по лидогенерации — не грейд: отсекаем lead gen/generation,
    # «лиды», «лидген», «лидогенерация»; тимлид/техлид — грейд
    (re.compile(
        r"(?i)\blead\b(?!\s*(?:gen\w*|generation))"
        rf"|{_WB}(?:техлид\w*|тимлид\w*|(?:тех)?лид(?!ген|огенер|ы(?![\wа-яё]))\w*)"),
        "lead", False),
    (re.compile(r"(?i)\b(?:senior|sen\b|сень\w*|синь\w*)\b"), "senior", False),
    (re.compile(r"(?i)\b(?:middle|mid\b|мид\w*)\b"), "middle", False),
    (re.compile(r"(?i)\b(?:junior|jun\b|джун\w*)\b"), "junior", False),
    (re.compile(r"(?i)\b(?:intern|стаж[её]р\w*|trainee)\b"), "intern", False),
]

GRADE_TITLES: dict[str, str] = {
    "intern": "Intern", "junior": "Junior", "middle": "Middle",
    "senior": "Senior", "lead": "Lead", "c_level": "C-Level",
}


def detect_grade(text: str, title: str = "") -> str:
    """Грейд по заголовку и началу текста: 'c_level' > 'lead' > … > ''.

    «руководитель/директор» считаем только в заголовке: в теле текста это
    чаще «подчиняетесь руководителю», а не уровень самой вакансии.
    """
    title_s = title or ""
    head = (text or "")[:400]
    for rx, grade, title_only in GRADE_TOKENS:
        if title_only:
            if rx.search(title_s):
                return grade
        elif rx.search(title_s) or rx.search(head):
            return grade
    return ""


# ------------------------------------------------------------------ зарплата

_NUM = r"(?:\d{1,3}(?:[.,\u00a0\s]\d{3})+|\d+(?:[.,]\d+)?)"
# валюта: буквенные коды/слова — только как отдельное слово (иначе «KZT» читалось
# как «K»-тысяча), символы — как есть
_CUR = (r"(?:(?:eur|euro|евро|gbp|chf|pln|kzt|aed|try|gel|amd|byn|cad|aud"
        r"|usdt|usdc|usd|dollar\w*|долл\w*|uah|грн\w*|руб\w*|rub|rsd|тенге|тг)"
        r"(?![A-Za-zА-Яа-яЁё])|\$|₽|€|£|₸|₴|₾|zł)")
# множитель: к/k — только отдельной буквой (не «KZT», не «kubernetes»),
# тыс/т.р. — тысячи, млн/mln/million — миллионы
_KS = (r"(?:(?:к|k)(?![A-Za-zА-Яа-яЁё])|тыс\w*|т\.\s?р\.?|млн\w*|mln\b|million\w*)")
# «3 года», «5+ лет», «2 years» — это опыт, а не деньги
_NOT_EXP = (r"(?!\s*(?:\+\s*)?(?:лет|года?|годам\w*|г\.|мес(?:яц\w*|\.)?|"
            r"years?|yrs?|months?)(?![A-Za-zА-Яа-яЁё]))")

SALARY_RE = re.compile(
    rf"""(?ix)
    (?:
        (?P<pre_cur>{_CUR})\s*
        (?P<lo1>{_NUM})
        (?:\s*(?P<klo1>{_KS}))?
        (?:\s*(?:[–—-]|\sдо\s|\sto\s)\s*(?:{_CUR}\s*)?(?P<hi1>{_NUM}))?
        (?:\s*(?P<khi1>{_KS}))?
      |
        (?P<from>(?:от|до|up\s+to)\s+)?
        (?P<lo2>{_NUM})
        (?:\s*(?P<klo2>{_KS}))?
        (?:\s*(?:[–—-]|\sдо\s|\sto\s)\s*(?:{_CUR}\s*)?(?P<hi2>{_NUM}))?
        (?:\s*(?P<khi2>{_KS}))?
        (?:\s*(?P<plus>\+))?
        {_NOT_EXP}
        \s*
        (?P<post_cur>{_CUR})?
    )
    (?:\s*(?:gross|net|на\s+руки|до\s+вычета)\b)?
    (?:\s*(?P<unit>в\s+час|/час\w*|за\s+час|в\s+месяц|/мес\w*|/month\w*|per\s+month|monthly
        |в\s+нед\w*|/нед\w*|per\s+week|weekly|в\s+год|/год\w*|per\s+year|/year\w*|/yr\b|per\s+annum|annually|p\.a\.
        |/hour\w*|per\s+hour|hourly))?
    """,
)

# Валютное слово/символ где угодно в тексте (для поиска в той же строке и
# для правила «₽ по умолчанию только если валюты нет вообще»)
_ANY_CUR_RE = re.compile(
    r"(?i)(?<![\wа-яё])(?:eur|euro|евро|gbp|chf|pln|kzt|aed|try|gel|amd|byn|"
    r"cad|aud|usdt|usdc|usd|dollar\w*|долл\w*|uah|грн\w*|руб\w*|rub|rsd|тенге|тг|\$|₽|€|£|₸|₴|₾|zł)")

_CURRENCY_MAP = {
    "$": "$", "dollar": "$", "dollars": "$", "долл": "$",
    "usd": "USD", "usdt": "USDT", "usdc": "USDC",
    "₽": "₽", "rub": "₽", "руб": "₽",
    "€": "EUR", "eur": "EUR", "euro": "EUR", "евро": "EUR",
    "£": "GBP", "gbp": "GBP",
    "uah": "UAH", "грн": "UAH",
    "rsd": "RSD", "chf": "CHF", "pln": "PLN", "kzt": "KZT", "aed": "AED",
    "try": "TRY", "gel": "GEL", "amd": "AMD", "byn": "BYN",
    "cad": "CAD", "aud": "AUD",
    "₸": "KZT", "тенге": "KZT", "тг": "KZT", "₴": "UAH", "₾": "GEL", "zł": "PLN",
}
_UNIT_MAP = {
    "/мес": "/мес", "в месяц": "/мес", "/month": "/мес", "per month": "/мес", "monthly": "/мес",
    "/час": "/час", "в час": "/час", "за час": "/час", "/hour": "/час", "per hour": "/час", "hourly": "/час",
    "/нед": "/нед", "в неделю": "/нед", "в нед": "/нед", "/week": "/нед", "per week": "/нед", "weekly": "/нед",
    "/год": "/год", "в год": "/год", "/year": "/год", "per year": "/год",
    "/yr": "/год", "per annum": "/год", "annually": "/год", "p.a.": "/год",
}


def _to_number(raw: str) -> float:
    s = raw.replace("\u00a0", "").replace(" ", "").strip()
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", s):
        return float(s.replace(",", "").replace(".", ""))
    if "," in s and "." in s:
        s = s.replace(",", "")
    return float(s.replace(",", ".") or 0)


def _fmt(n: float) -> str:
    return f"{int(round(n)):,}".replace(",", " ")


def _currency_of(cur: str) -> str:
    c = (cur or "").lower().strip()
    if not c:
        return ""
    for key in sorted(_CURRENCY_MAP, key=len, reverse=True):
        if c.startswith(key):
            return _CURRENCY_MAP[key]
    return c.upper()


def _multiplier(raw: str | None) -> int:
    """Множитель границы: млн/mln/million → 1 000 000, к/k/тыс/т.р. → 1 000."""
    r = (raw or "").lower()
    if not r:
        return 1
    return 1_000_000 if r.startswith(("млн", "mln", "million")) else 1000


def _unit_of(raw: str | None) -> str:
    u = (raw or "").lower().strip()
    for key, canon in _UNIT_MAP.items():
        if u.startswith(key):
            return canon
    return ""


def parse_salary(text: str) -> str:
    """Первая распознанная зарплата («3 000 – 5 000 $/мес»); '' = не нашли.

    Суффикс к/k/тыс/т.р./млн у любой границы: есть у одной — вторая (если ≤ 999)
    берёт тот же множитель (3к-4к, 3-4к, 1,5-2 млн). «К» — только отдельной
    буквой: «KZT» и «kubernetes» суффиксом не считаются. Число перед «лет/года/
    years» — опыт, не деньги. Валюта: рядом с числом → в любой точке той же
    строки (тогда число должно быть ≥ 100 или с суффиксом); ₽ по умолчанию —
    только если во всём тексте нет ни одного валютного слова/символа.
    """
    for m in SALARY_RE.finditer(text):
        g = m.groupdict()
        lo_raw, hi_raw = g.get("lo1") or g.get("lo2"), g.get("hi1") or g.get("hi2")
        if not lo_raw and not hi_raw:
            continue
        ks_lo = g.get("klo1") or g.get("klo2")
        ks_hi = g.get("khi1") or g.get("khi2")
        klo, khi = bool(ks_lo), bool(ks_hi)
        cur_raw = g.get("pre_cur") or g.get("post_cur") or ""
        adjacent_cur = bool(cur_raw)
        if not cur_raw:
            # валюта может стоять в той же строке отдельно от числа
            ls = text.rfind("\n", 0, m.start()) + 1
            le = text.find("\n", m.start())
            line = text[ls:le if le != -1 else len(text)]
            lm = _ANY_CUR_RE.search(line)
            if lm:
                cur_raw = lm.group(0)
        if not cur_raw and not (klo or khi):
            continue
        if not cur_raw:
            if _ANY_CUR_RE.search(text):
                continue
            cur_raw = "₽"

        def val(raw: str | None, own: str | None, other: str | None) -> float | None:
            if raw is None:
                return None
            n = _to_number(raw)
            if own:
                n *= _multiplier(own)
            elif other and n <= 999:
                n *= _multiplier(other)   # суффикс у другой границы: 3-4к
            return n

        lo, hi = val(lo_raw, ks_lo, ks_hi), val(hi_raw, ks_hi, ks_lo)
        # валюта не рядом с числом и суффикса нет: мелкое число (<100) — не деньги
        if not adjacent_cur and not (klo or khi) \
                and max(x for x in (lo, hi) if x is not None) < 100:
            continue

        unit_s = _unit_of(g.get("unit"))
        cur_s = _currency_of(cur_raw)
        from_kw = (g.get("from") or "").strip().lower()
        if lo and hi:
            return f"{_fmt(lo)} – {_fmt(hi)} {cur_s}{unit_s}".replace(" /", "/").strip()
        if from_kw in ("до", "up to"):
            return f"до {_fmt(hi or lo)} {cur_s}{unit_s}".replace(" /", "/").strip()
        prefix = "от" if (from_kw or g.get("plus")) else ""
        n = lo if lo is not None else hi
        if n is None:
            continue
        return f"{prefix}{' ' if prefix else ''}{_fmt(n)} {cur_s}{unit_s}".replace(" /", "/").strip()
    return ""


# ------------------------------------------------------------------ служебные строки каналов

_TAG_TOKEN_RE = re.compile(r"#\S+")
_COUNTER_WORDS_RE = re.compile(
    r"(?i)\b(?:вакан(?:сия|сии|ия)|работа|резюме|job|jobs|career|hiring|hot|urgent)\b")
_COUNTER_RESIDUE_RE = re.compile(r"[\d№#.,:;·|—–\-\s]+")


def is_counter_line(ln: str) -> bool:
    """Служебная строка без названия: номер-счётчик и/или хэштеги."""
    if not (ln or "").strip():
        return False
    s = _TAG_TOKEN_RE.sub("", ln)
    s = _COUNTER_WORDS_RE.sub(" ", s)
    return not _COUNTER_RESIDUE_RE.sub("", s)


def list_items_after(lines: list[str], start: int, max_items: int = 2,
                     cap: int = 70) -> str:
    """Первые пункты списка после строки-подводки («Требуются:»)."""
    items: list[str] = []
    for ln in lines[start:start + max_items + 1]:
        s = ln.strip()
        if not s:
            break
        bare = s.lstrip("▪▫•●○·*–—-›→\ufe0f ")
        if not bare or is_counter_line(s):
            break
        items.append(bare)
        if len(" / ".join(items)) > cap or len(items) >= max_items:
            break
    if not items:
        return ""
    joined = " / ".join(items)
    return joined if len(joined) <= cap + 20 else items[0]


# ------------------------------------------------------------------ чистка заголовка

_EDGE_NOISE = (
    "\U0001F000-\U0001FAFF"   # эмодзи
    "\u2600-\u27BF"
    "\u2B00-\u2BFF"
    "\uFE0F\u200D"
    " \t|•●○▪▫◾◆◇▸▶→»«—–\\-·:,.!*_~"
)
_LEAD_NOISE_RE = re.compile(f"^[{_EDGE_NOISE}]+")
_TAIL_NOISE_RE = re.compile(f"[{_EDGE_NOISE}]+$")
_TAG_PUNCT = ".,!?:;*_~"
_GENERIC_TAGS = frozenset((
    "вакансия", "вакансії", "работа", "требуется", "ищем", "hiring", "job", "jobs",
    "remote", "удаленка", "удалёнка", "удаленно", "удалённо", "career", "careers",
    "срочно", "urgent", "urgently", "hot", "open", "opening", "fulltime",
    "full_time", "parttime", "part_time", "резюме", "cv",
    # v1.8 T3: служебные хэштеги, не дающие навыков/ролей
    "vacancy", "vacancies", "вакансии", "it", "itjobs", "hr", "jobsearch",
    "работа_удаленно", "ищуработу", "нужнысотрудники",
))
_COUNTER_HEAD_RE = re.compile(r"^\d+[\s.,:№|—–-]*(?=#\S)")
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-zа-яё])(?=[A-ZА-ЯЁ])")
_SHORT_PREPS = frozenset((
    "of", "and", "in", "for", "at", "the", "a", "an", "to", "or", "by", "on",
    "на", "в", "и", "для", "или", "от", "к",
))


def _beautify_camel(tag: str) -> str:
    """«headOfSupport» → «Head of Support»."""
    parts = _CAMEL_SPLIT_RE.split(tag)
    out: list[str] = []
    for i, p in enumerate(parts):
        if i and p.lower() in _SHORT_PREPS:
            out.append(p.lower())
        else:
            out.append(p[:1].upper() + p[1:])
    return " ".join(out)


def clean_title(title: str) -> str:
    """Заголовок для показа: без эмодзи по краям и хэштег-хвостов источника."""
    raw = " ".join((title or "").split())
    if not raw:
        return ""
    m = _COUNTER_HEAD_RE.match(raw)
    if m:
        tags = [w.lstrip("#").strip(_TAG_PUNCT)
                for w in raw[m.end():].split() if w.startswith("#")]
        specific = [t for t in tags if t.lower() not in _GENERIC_TAGS]
        pick = specific[0] if specific else (tags[0] if tags else "")
        if pick:
            return _beautify_camel(pick)
        raw = raw[m.end():].strip()
    words = raw.split(" ")
    if words[0].startswith("#") and all(w.startswith("#") for w in words):
        tags = [w.lstrip("#").strip(_TAG_PUNCT) for w in words]
        specific = [t for t in tags if t.lower() not in _GENERIC_TAGS]
        pick = specific[0] if specific else (tags[0] if tags else "")
        return _beautify_camel(pick) if pick else ""
    # срезаем хвостовые хэштеги: «Senior Dev #Web3 #Crypto» → «Senior Dev»
    while words and words[-1].startswith("#"):
        words.pop()
    raw = " ".join(words)
    raw = _LEAD_NOISE_RE.sub("", raw)
    raw = _TAIL_NOISE_RE.sub("", raw)
    return raw.strip()


# ------------------------------------------------------------------ дедуп

_NONWORD_RE = re.compile(r"[\W_]+", re.UNICODE)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_AT_MENTION_RE = re.compile(r"@[A-Za-z0-9_]+")


def _norm_text(s: str) -> str:
    s = (s or "").lower().replace("ё", "е")
    s = _NONWORD_RE.sub(" ", s)
    return " ".join(s.split())[:60]


def dedup_hash(title: str, company: str) -> str:
    """Отпечаток содержимого: совпал — это та же вакансия из другого источника."""
    blob = f"{_norm_text(title)}|{_norm_text(company)}"
    return f"{zlib.crc32(blob.encode('utf-8')) & 0xFFFFFFFF:08x}"


def normalize_for_dedup(text: str) -> str:
    """Канонический вид текста для дедупликации между источниками.

    Нижний регистр, ё→е, без ссылок, @упоминаний, эмодзи и любых
    небуквенно-цифровых символов, пробелы схлопнуты. Один и тот же пост,
    переформатированный в трёх каналах, даёт одну и ту же строку.
    """
    s = (text or "").lower().replace("ё", "е")
    s = _URL_RE.sub(" ", s)
    s = _AT_MENTION_RE.sub(" ", s)
    s = _NONWORD_RE.sub(" ", s)
    return " ".join(s.split())


def content_fingerprint(title: str, company: str, description: str) -> str:
    """Отпечаток содержимого вакансии (sha256[:32]): заголовок|компания|описание."""
    blob = "|".join((
        normalize_for_dedup(title)[:60],
        normalize_for_dedup(company)[:40],
        normalize_for_dedup(description)[:400],
    ))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def contact_dedup_key(title: str, company: str, contact_value: str) -> str:
    """Ключ дедупа «один рекрутер — одна вакансия»: та же должность в той же
    компании на тот же контакт. Пустой контакт → "" (ключа нет)."""
    if not (contact_value or "").strip():
        return ""
    blob = "|".join((
        normalize_for_dedup(title)[:60],
        normalize_for_dedup(company)[:40],
        contact_value.strip().lstrip("@").lower(),
    ))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def dedup_token_set(title: str, company: str, description: str) -> frozenset[str]:
    """Множество нормализованных токенов вакансии (v1.4, нечёткий дедуп).

    Порядок слов не важен: репост с добавленной шапкой/хэштегами даёт
    почти то же множество. Токены короче 3 символов (предлоги, огрызки
    эмодзи) — шум, отбрасываем. @упоминания и ссылки уже вырезаны
    normalize_for_dedup: хэштеги-синонимы не влияют на сравнение.
    """
    blob = " ".join((title or "", company or "", description or ""))
    return frozenset(
        t for t in normalize_for_dedup(blob).split() if len(t) >= 3)


def token_overlap(a: frozenset[str], b: frozenset[str]) -> float:
    """Коэффициент пересечения множеств токенов: |A∩B| / min(|A|, |B|).

    Делим на меньшее множество: репост — это исходный текст плюс шапка и
    хэштеги, поэтому «исходное целиком лежит внутри репоста» даёт ~1.0,
    а у двух разных вакансий одного рекрутера пересечение заметно ниже.
    """
    if not a or not b:
        return 0.0
    return len(a & b) / min(len(a), len(b))


def token_set_contains(a: frozenset[str], b: frozenset[str]) -> bool:
    """v1.5: репост как вложенность множеств токенов.

    Репост — это исходный текст ПЛЮС шапка/хэштеги: меньшее множество
    целиком лежит в большем (в пересечении — 100% меньшего). Правило
    «пересечение ≥ 0.8 по меньшему» принимало за репост и шаблон одной
    компании с ДРУГОЙ должностью: ~95% общих токенов при паре заменённых
    слов — и вторая вакансия молча терялась. Теперь заменённый токен
    (должность, грейд, стек) разрушает вложимость — это другая вакансия.
    Цена допуска: репост с отредактированным словом изредка доезжает до
    модерации видимым дублем — это лучше тихой потери.
    """
    if not a or not b:
        return False
    return a <= b or b <= a


def is_bot_username(name: str) -> bool:
    """v1.5: юзернеймы TG-ботов обязаны заканчиваться на «bot» (правила
    Telegram). «@xxx_bot» из футера поста — бот, а не рекрутер: таким
    «контактом» в карточке не может быть человек."""
    return (name or "").strip().lstrip("@").lower().endswith("bot")


def normalize_tg_contact(raw: str) -> tuple[str, str] | None:
    """Ручной ввод контакта: @name | name | t.me/name | https://t.me/name |
    telegram.me/name → (username, url). None — не похоже на TG-контакт.

    Username обязан соответствовать ^[A-Za-z][A-Za-z0-9_]{4,31}$ (правила
    Telegram), иначе ссылка t.me/... соберётся кривой.
    """
    s = (raw or "").strip()
    if not s:
        return None
    m = re.fullmatch(
        r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z][A-Za-z0-9_]{4,31})/?",
        s, re.IGNORECASE)
    if m:
        u = m.group(1)
        return u, f"https://t.me/{u}"
    m = re.fullmatch(r"@?([A-Za-z][A-Za-z0-9_]{4,31})", s)
    if m:
        u = m.group(1)
        return u, f"https://t.me/{u}"
    return None


def normalize_channel_ref(raw: str) -> str:
    """Ссылка на канал → голое имя: https://t.me/name, t.me/s/name, @name, name."""
    s = (raw or "").strip()
    s = re.sub(r"^https?://", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^(?:t\.me|telegram\.me)/(?:s/)?", "", s, flags=re.IGNORECASE)
    s = s.lstrip("@").strip()
    return s.split("/")[0].split("?")[0].strip()


# ------------------------------------------------------------------ русский язык

_CYR_RE = re.compile(r"[а-яё]")
_LAT_RE = re.compile(r"[a-z]")


def looks_russian(text: str, threshold: float = 0.25) -> bool:
    """Достаточно ли кириллицы, чтобы считать текст русским.

    Порог 25%: описания вакансий часто пестрят английскими технологиями
    («Python, SQL, Docker»), но язык изложения — русский.
    """
    if not text:
        return False
    sample = text[:2000].lower()
    cyr = len(_CYR_RE.findall(sample))
    lat = len(_LAT_RE.findall(sample))
    return cyr > 0 and cyr / (cyr + lat) >= threshold


# Маркеры английского: служебные слова + словарь объявлений о работе. Одной
# доли латиницы мало: немецкий/польский/испанский/турецкий — тоже латиница.
_EN_MARKERS = frozenset((
    "the", "and", "for", "with", "you", "your", "our", "we", "are", "is", "will",
    "to", "of", "in", "on", "at", "as", "be", "have", "has", "an", "or", "from",
    "hiring", "apply", "looking", "join", "seeking", "required", "requirements",
    "responsibilities", "experience", "skills", "salary", "benefits", "remote",
    "position", "vacancy", "team", "contact", "dm", "about", "role", "work",
    "full-time", "part-time", "per", "month", "year", "years",
))
_WORD_RE = re.compile(r"[a-z][a-z'\-]*")
EN_MIN_MARKERS = 2        # для обычных текстов
EN_SHORT_WORDS = 12       # короче — хватает одного маркера (заголовки/короткие карточки)


def looks_english(text: str, threshold: float = 0.7) -> bool:
    """Английский ли текст: доля латиницы ≥ threshold И ≥ EN_MIN_MARKERS РАЗНЫХ
    английских слов-маркеров в первых 2000 символах (для коротких — 1)."""
    if not text:
        return False
    sample = text[:2000].lower()
    cyr = len(_CYR_RE.findall(sample))
    lat = len(_LAT_RE.findall(sample))
    if not (lat > 0 and lat / (cyr + lat) >= threshold):
        return False
    words = _WORD_RE.findall(sample)
    need = 1 if len(words) < EN_SHORT_WORDS else EN_MIN_MARKERS
    return len(set(words) & _EN_MARKERS) >= need


def is_allowed_language(text: str, langs: tuple[str, ...] | list[str]) -> bool:
    """Проходит ли текст языковой фильтр воркера (VACANCY_LANGS).

    True, если текст распознан русским и «ru» разрешён, либо английским
    и «en» разрешён. Пустой список langs — фильтр выключен (всё проходит).
    """
    allowed = {str(x).strip().lower() for x in (langs or ()) if str(x).strip()}
    if not allowed:
        return True
    if "ru" in allowed and looks_russian(text):
        return True
    if "en" in allowed and looks_english(text):
        return True
    return False
