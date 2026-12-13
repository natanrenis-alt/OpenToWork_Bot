"""Разбор свободного текста вакансии → ParsedVacancy (посты каналов, ввод рекрутера).

Портировано из проекта А (textparse.py): заголовок/компания/зарплата/грейд/
формат/скиллы/контакты из как-угодно отформатированного текста. Никогда не
бросает исключение по содержимому.
"""
from __future__ import annotations

import re
import zlib
from datetime import date

from .parsing import (
    MENTION_BLOCKLIST, MENTION_RE, TELEGRAM_LINK_RE,
    TG_RESOLVE_RE, TG_SERVICE_PATHS, TG_USER_RE, TGContact, ParsedVacancy,
    detect_grade, detect_location, detect_work_format, is_bot_username,
    is_counter_line, list_items_after, parse_salary, _GENERIC_TAGS,
)

# ---------------------------------------------------------------- заголовок

# v1.8 T2: префикс метки — 0–N групп из ≤4 небуквенных символов (эмодзи
# 🏢/✅/▪️, маркеры •/-/–), каждая с необязательным пробелом после
_LABEL_LEAD = r"^\s*(?:[^\w\s]{1,4}\s*)*"
_LABEL_RE = {
    # v1.8 T2: добавлены ключи «профессия», «специальность», «vacancy»
    "title": re.compile(
        r"(?i)" + _LABEL_LEAD +
        r"(?:должность|позиция|вакансия|профессия|специальность|title|"
        r"position|role|vacancy)\s*[::]\s*(.+)$"),
    # v1.8 T2: добавлены ключи «организация», «заказчик», «компания-работодатель»
    "company": re.compile(
        r"(?i)" + _LABEL_LEAD +
        r"(?:компания(?:-работодатель)?|организация|заказчик|работодатель|"
        r"company|employer|от\s+компании)\s*[::]\s*(.+)$"),
    # v1.8 T2: захардкоженная группа (?:📍|🌍|🗺) заменена на _LABEL_LEAD;
    # добавлены ключи «страна», «офис», «где»
    "location": re.compile(
        r"(?i)" + _LABEL_LEAD +
        r"(?:локация|город|место|страна|офис|где|location|city|place)"
        r"\s*[::]\s*(.+)$"),
}
_COMPANY_INLINE_RE = re.compile(
    r"(?i)(?:(?:в|от)\s+компани[июя]\s+([A-Za-zА-Яа-яЁё0-9&.\- ]{2,40})"
    r"|компания\s+([A-Za-zА-Яа-яЁё0-9&.\-]{2,120}?)\s+"
    r"(?:ищет|приглашает|открыла|набирает|в\s+поиске))")
_HEADER_SPLIT_RE = re.compile(r"\s*(?:\||@|—|–|·)\s*")
_TITLE_STOP_RE = re.compile(
    r"(?i)\d|remote|удал|офис|гибрид|hybrid| onsite|зарплат|salary|удалённ")
_MD_TITLE_RE = re.compile(r"^(?:\*{2}(?P<b>[^*]+?)\*{2}|#{1,4}\s+(?P<h>.+?))\s*(?P<rest>.*)$")

_EMPLOYMENT_TOKENS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?i)\b(?:full[-\s]?time|полн\w*\s+занят\w*|fulltime)\b"), "Full-time"),
    (re.compile(r"(?i)\b(?:part[-\s]?time|частичн\w*\s+занят\w*|parttime)\b"), "Part-time"),
    (re.compile(r"(?i)\b(?:contract|контракт\w*|подряд)\b"), "Contract"),
    (re.compile(r"(?i)\b(?:internship|стажировка)\b"), "Internship"),
]

# ---------------------------------------------------------------- скиллы

_SKILLS: list[str] = [
    "solidity", "vyper", "rust", "golang", "foundry", "hardhat",
    "ethers.js", "web3.js", "evm", "solana", "polygon", "arbitrum",
    "defi", "dao", "nft", "dex", "cex", "tron", "ton",
    "smart contracts", "tokenomics", "trading", "market making", "quant",
    "python", "javascript", "typescript", "react", "vue", "next.js", "node.js",
    "nestjs", "express", "fastapi", "django", "flask", "php", "laravel",
    "java", "kotlin", "swift", "flutter", "react native", "c#", "c++", "go",
    "postgres", "postgresql", "mysql", "mongodb", "redis", "kafka", "rabbitmq",
    "grpc", "graphql", "docker", "kubernetes", "terraform", "aws", "gcp",
    "azure", "ci/cd", "linux", "bash", "nginx",
    "devops", "sre", "qa", "selenium", "playwright", "cypress",
    "ml", "pytorch", "tensorflow", "figma", "css", "html", "unity",
    "analytics", "bi", "tableau", "power bi", "sql", "1c",
]
_SKILL_RE = {s: re.compile(rf"(?i)(?<![\w#+]){re.escape(s)}(?![\w#+])") for s in _SKILLS}
_HASHTAG_RE = re.compile(r"(?<!\w)#([a-zA-Zа-яА-ЯёЁ][\w-]{1,30})")
# v1.8 T3: неоднозначные короткие слова («go» в «we go beyond», «bi» в
# «BI team») засчитываются навыками ТОЛЬКО из заголовка, строки-списка
# стека или хэштега — не из произвольного текста поста
_AMBIGUOUS_SKILLS = frozenset(
    {"go", "express", "bi", "ml", "ton", "dao", "dex", "cex", "tron", "polygon"})
# v1.8 T3: строка-список стека: «Стек: Go, PostgreSQL», «Stack: …»,
# «Навыки: …», «Требования: …» — с эмодзи/маркером впереди (T2)
_STACK_LINE_RE = re.compile(
    r"(?i)" + _LABEL_LEAD +
    r"(?:стек|stack|навыки|skills|технологии|tech|требования|requirements)\s*[::]")


def _extract_skills(text: str, title: str) -> list[str]:
    found: list[tuple[int, str]] = []
    # v1.8 T3: неоднозначные навыки ищем только в заголовке и строках стека
    stack_text = "\n".join(
        ln for ln in text.splitlines() if _STACK_LINE_RE.match(ln))
    for skill, rx in _SKILL_RE.items():
        if skill in _AMBIGUOUS_SKILLS:
            m = rx.search(title) or rx.search(stack_text)
            if m:
                found.append((m.start(), skill))
            continue
        m = rx.search(title) or rx.search(text)
        if m:
            found.append((m.start(), skill))
    for m in _HASHTAG_RE.finditer(text):
        tag = m.group(1)
        # v1.8 T3: стоп-лист хэштегов — общий _GENERIC_TAGS из parsing.py
        if len(tag) >= 3 and tag.lower() not in _GENERIC_TAGS:
            found.append((m.start(), tag))
    found.sort(key=lambda p: p[0])
    out: list[str] = []
    seen: set[str] = set()
    for _, s in found:
        k = s.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(s)
        if len(out) >= 10:
            break
    return out


# ---------------------------------------------------------------- контакты


# v1.5: t.me/s/<name> — веб-превью КАНАЛА (имя может быть однобуквенным
# «s», TELEGRAM_LINK_RE такие ссылки не ловит вовсе — минимум 3 символа)
_CHANNEL_PREVIEW_RE = re.compile(
    r"""(?:https?://)?(?:t\.me|telegram\.me)/s/([a-zA-Z][a-zA-Z0-9_]{2,31})""",
    re.IGNORECASE)


def _channel_names_in_text(text: str) -> set[str]:
    """v1.5: имена, раскрытые в этом же тексте как КАНАЛЫ.

    t.me/s/<name> — веб-превью канала, t.me/<name>/<id> — пост в канале
    (у личных юзернеймов хвоста-идентификатора не бывает). Футер-подпись
    «@some_channel» при наличии такой ссылки — подпись канала, а не
    личный контакт рекрутера, даже если канала нет в таблице channels
    (блок-лист воркера знает только свои каналы).
    """
    names: set[str] = set()
    for m in _CHANNEL_PREVIEW_RE.finditer(text or ""):
        names.add(m.group(1).lower())
    for m in TELEGRAM_LINK_RE.finditer(text or ""):
        username = m.group(1).strip().lstrip("@")
        rest = (m.group(2) or "").strip()
        if rest:                                  # t.me/<name>/<id>
            names.add(username.lower())
    return names


# v2.3: футер «Больше вакансий в канале: @xxx» — подпись канала, а не контакт
# рекрутера. Строка с признаком футера и БЕЗ признака контакта
# («писать», «контакт», «резюме», «apply», «dm» …) контактов не даёт.
_FOOTER_CUE_RE = re.compile(
    r"(?i)(?:наш\w*\s+(?:канал|чат)|подпи[сш]\w+|больше\s+вакансий|ещ[её]\s+вакансии"
    r"|вакансии\s+(?:тут|здесь|в\s+канале)|канал|(?<![\wа-яё])чат(?![\wа-яё])"
    r"|channel|subscribe|join\s+us|more\s+(?:jobs|vacancies)|our\s+(?:channel|chat))")
_CONTACT_CUE_RE = re.compile(
    r"(?i)(?:(?<![\wа-яё])(?:писа\w+|пиши\w*|контакт\w*|резюме|отклик\w*|связ\w+|рекрутер\w*)"
    r"|(?<![\wа-яё])hr(?![\wа-яё])|contact|apply|(?<![\w])dm(?![\w])|(?<![\w])cv(?![\w])"
    r"|resume|recruiter|telegram|(?<![\wа-яё])(?:тг|tg|тлг)(?![\wа-яё]))")


def _footer_spans(text: str) -> list[tuple[int, int]]:
    """Диапазоны символов строк-футеров (подпись канала без контакта)."""
    spans: list[tuple[int, int]] = []
    pos = 0
    for ln in (text or "").split("\n"):
        end = pos + len(ln)
        if _FOOTER_CUE_RE.search(ln) and not _CONTACT_CUE_RE.search(ln):
            spans.append((pos, end))
        pos = end + 1
    return spans


def collect_contacts(text: str, *, blocklist: frozenset[str] = frozenset()) -> list[TGContact]:
    """TG-контакты из текста: t.me/ссылки, tg://…, @упоминания (приоритет: ссылки).

    v1.5: боты (юзернеймы на «bot») и каналы (имена из t.me/s/<name> и
    t.me/<name>/<id> того же текста) личными контактами не считаются —
    раньше футер «@some_channel» или «@xxx_bot» становился «Рекрутером»
    в карточке. Ссылки на посты каналов (kind="channel") остаются как
    раньше — это осознанный фолбэк «Канал рекрутера».
    """
    contacts: list[TGContact] = []
    seen: set[str] = set()
    channelish = _channel_names_in_text(text)
    footers = _footer_spans(text)

    def _in_footer(pos: int) -> bool:
        return any(a <= pos <= b for a, b in footers)

    def _add(c: TGContact) -> None:
        key = f"{c.kind}:{c.value.lower()}"
        if key in seen:
            return
        seen.add(key)
        contacts.append(c)

    for m in TG_RESOLVE_RE.finditer(text):
        u = m.group(1).strip().lstrip("@")
        if _in_footer(m.start()):
            continue
        if (u.lower() in MENTION_BLOCKLIST or u.lower() in blocklist
                or is_bot_username(u) or u.lower() in channelish):
            continue
        _add(TGContact("username", u, f"@{u}", f"https://t.me/{u}", "body"))

    for m in TG_USER_RE.finditer(text):
        uid = m.group(1)
        _add(TGContact("user_id", uid, f"tg://user?id={uid}", f"tg://user?id={uid}", "body"))

    for m in TELEGRAM_LINK_RE.finditer(text):
        username = m.group(1).strip().lstrip("@")
        rest = (m.group(2) or "").strip()
        low = username.lower()
        if low in TG_SERVICE_PATHS or low in MENTION_BLOCKLIST or low in blocklist:
            continue
        if username.startswith("+"):
            continue
        if not rest and _in_footer(m.start()):
            continue
        if rest:  # t.me/channel/123 — пост в канале
            _add(TGContact("channel", username + rest, f"{username}{rest}",
                           f"https://t.me/{username}{rest}", "body"))
        else:
            if is_bot_username(username) or low in channelish:
                continue
            _add(TGContact("username", username, f"@{username}", f"https://t.me/{username}", "body"))

    for m in MENTION_RE.finditer(text):
        u = m.group(1).strip().lstrip("@")
        low = u.lower()
        if _in_footer(m.start()):
            continue
        if (low in MENTION_BLOCKLIST or low in TG_SERVICE_PATHS or low in blocklist
                or len(u) < 4 or is_bot_username(u) or low in channelish):
            continue
        _add(TGContact("username", u, f"@{u}", f"https://t.me/{u}", "mention"))

    return contacts


# ---------------------------------------------------------------- сборка


def _clean_lines(text: str) -> list[str]:
    out: list[str] = []
    for ln in text.splitlines():
        ln = re.sub(r"\*{1,2}(.+?)\*{1,2}", r"\1", ln)
        ln = re.sub(r"(?<=\s)_{1,2}(\S(?:[^_]*?\S)?)_{1,2}(?=\s|$)", r"\1", ln)
        ln = ln.rstrip()
        if ln or (out and out[-1] != ""):
            out.append(ln)
    while out and out[-1] == "":
        out.pop()
    return out


def _is_header_like(line: str) -> bool:
    s = line.strip()
    return 0 < len(s) <= 90 and not re.search(r"[.!?](\s|$)", s[:-1] or s)


def _split_title_company(header: str) -> tuple[str, str]:
    parts = [p.strip() for p in _HEADER_SPLIT_RE.split(header) if p.strip()]
    if len(parts) >= 2 and not _TITLE_STOP_RE.search(parts[1]) and len(parts[1]) <= 80:
        return parts[0], parts[1]
    # v1.8 T1: «Должность at Компания» — латинское « at » как разделитель:
    # правая часть обязана начинаться с заглавной и содержать ≤3 слов;
    # скобочная приписка («(Berlin / Remote EU)») в компанию не попадает
    m = _AT_SPLIT_RE.search(header)
    if m:
        left = header[:m.start()].strip()
        right = _PAREN_PART_RE.sub("", header[m.end():]).strip()
        if (left and right and right[0].isupper()
                and len(right.split()) <= 3
                and not _TITLE_STOP_RE.search(right) and len(right) <= 80):
            return left, right
    return header, ""


# ---------------------------------------------------------------- fallback-заголовок

# Конец предложения: точка/!/? с пробелом или концом строки после него
_SENT_END_RE = re.compile(r"[.!?](?=\s|$)")
# v1.8 T1: приветствие в начале строки — не заголовок («Привет! Ищем…»);
# \b не даёт «hi» выхватить начало «Hiring», «привет» — «Приветствуем»
_GREETING_RE = re.compile(
    r"(?i)^(?:всем\s+привет|привет|добрый\s+(?:день|вечер|утро)|здравствуйте|"
    r"hello|hi|hey|друзья|коллеги)\b[!.,:;\s-]*")
# v1.8 T1: хвост условий в заголовке — «…, от 5000 usd», «…. €70-90k»
_COND_TAIL_RE = re.compile(
    r"(?i),\s*(?:от|до|зп|зарплата|оплата|salary|from|up to)\b|\.\s*[€$₽]")
# v1.8 T1: латинское « at » — разделитель «Должность at Компания»
_AT_SPLIT_RE = re.compile(r"(?i)\s+at\s+")
# v1.8 T1: скобочная приписка в компании: «Acme (Berlin / Remote EU)» → «Acme»
_PAREN_PART_RE = re.compile(r"\s*\([^()]*\)")
# Глагольные префиксы в начале поста: «Ищем …», «Требуется …» и т.п.
# v1.8 T1: добавлены «мы ищем», «мы в поиске», «в команду ищем»,
# «в команду требуется», «we are looking for», «looking for»,
# «открыта позиция», «открыта вакансия на позицию»; после глагола
# допускается необязательное прилагательное («крутого», «опытного»…);
# завершающие знаки — как у приветствия (в т.ч. «!» в «Hiring! …»),
# необязательные: строка из одного префикса («Открыта вакансия»)
# заголовком не считается
_TITLE_VERB_PREFIX_RE = re.compile(
    r"(?i)^(?:мы\s+ищем|мы\s+в\s+поиске|в\s+команду\s+ищем|в\s+команду\s+требуется|"
    r"we\s+are\s+looking\s+for|looking\s+for|"
    r"открыта\s+вакансия(?:\s+на\s+позицию)?|открыта\s+позиция|"
    r"ищем|ищу|требуется|нужен|нужна|открыта\s+вакансия|"
    r"we\s+are\s+hiring|hiring|в\s+поиске)"
    r"(?:\s*(?:крутого|крутую|опытного|опытную|талантливого|талантливую|"
    r"классного|классную|сильного|сильную|ответственного|ответственную))?"
    r"[!.,:;\s-]*")
# «Компания X ищет/приглашает …» — вводная фраза, не заголовок
_TITLE_COMPANY_INTRO_RE = re.compile(
    r"(?i)^(?:компания|в\s+компании|от\s+компании)\s+"
    r"[A-Za-zА-Яа-яЁё0-9&.\-]{2,120}?\s+"
    r"(?:ищет|ищем|приглашает|приглашаем|открыла|открыл|набирает|набираем|"
    r"в\s+поиске)[:\s-]+")


def _strip_title_prefixes(s: str) -> str:
    """Убрать вводные префиксы.

    v1.8 T1: строка, ЦЕЛИКОМ состоящая из вводной фразы («Открыта
    вакансия», «Мы ищем:»), возвращает "" — заголовка в ней нет, вызывающий
    код перейдёт к следующей строке. Если после удаления осталось меньше
    5 символов, но не пусто — оставляем как было (заголовок не должен
    опустеть)."""
    for _ in range(3):
        m = _TITLE_COMPANY_INTRO_RE.match(s) or _TITLE_VERB_PREFIX_RE.match(s)
        if not m:
            break
        rest = s[m.end():].lstrip()
        if len(rest.strip()) < 5:
            if not rest.strip():
                return ""
            break
        s = rest
    return s


def _intro_only_line(ln: str) -> bool:
    """v1.8 T1: строка-приветствие или строка-вводная («Открыта вакансия»,
    «Мы ищем:», «Привет!») — заголовка в ней нет: после удаления
    приветствия и вводных префиксов остаётся меньше 5 символов."""
    s = ln.strip()
    for _ in range(3):
        stripped = _GREETING_RE.sub("", s).strip()
        if stripped == s:
            break
        s = stripped
    if len(s) < 5:
        return True
    return len(_strip_title_prefixes(s).strip()) < 5


def _fallback_title(lines: list[str]) -> str:
    """Заголовок из первой содержательной строки (A4).

    v1.8 T1: приветствие в начале («Привет!», «Hello,») и вводные фразы
    («Мы ищем …», «Открыта вакансия») заголовком не являются — если строка
    после очистки опустела (<5 символов), берём следующую непустую строку
    без счётчиков канала и хэштегов. Префиксы срезаем ДО резки по концу
    предложения — иначе «Привет! Мы ищем X» обрезается по «!» и заголовком
    становится приветствие. Хвост условий («…, от 5000 usd», «…. €70-90k»)
    отрезаем. Длинный хвост режем по последнему пробелу до позиции 90 и
    добавляем «…» — никогда не режем посреди слова.
    """
    for ln in lines:
        s = ln.strip()
        if not s or is_counter_line(ln):
            continue
        # a) приветствие (может быть двойным: «Привет, друзья!»)
        for _ in range(3):
            stripped = _GREETING_RE.sub("", s).strip()
            if stripped == s:
                break
            s = stripped
        if len(s) < 5:
            continue
        # b) вводные префиксы — до резки по концу предложения
        s = _strip_title_prefixes(s).strip()
        if len(s) < 5:
            continue
        # c) первый конец предложения
        m = _SENT_END_RE.search(s)
        if m and m.start() > 0:
            s = s[:m.start()].rstrip(" ,;:-|") or s
        # d) хвост условий: «…, от 5000 usd» / «…. €70-90k»
        m = _COND_TAIL_RE.search(s)
        if m and m.start() > 0:
            s = s[:m.start()].rstrip(" ,;:-|") or s
        s = s.strip()
        if not s:
            continue
        if len(s) > 90:
            cut = s[:90]
            sp = cut.rfind(" ")
            if sp > 0:
                cut = cut[:sp]
            s = cut.rstrip(" ,;:-|") + "…"
        return s
    return ""


# v2.0 T2: нормализация строки заголовка -------------------------------------
# Приветствие — существующий _GREETING_RE из v1.8 T1 (см. выше): здесь
# только хвосты «… в нашу команду / в отдел продаж / для X компании» —
# это не должность: в вакансии они болтаются рядом с заголовком.
_TAIL_TEAM_RE = re.compile(
    r"(?i)\s+в\s+(?:нашу\s+|нашей\s+)?(?:команду|отдел|штат|компанию|проект)"
    r"(?:\s+\S+){0,2}$")
_TAIL_COMPANY_RE = re.compile(
    r"(?i)\s+(?:в|для)\s+\S+(?:\s+\S+)?\s+компани[июя]$")


def normalize_title_line(s: str) -> str:
    r"""v2.0 T2: убрать из строки заголовка мусор до и после должности.

    Порядок: (1) ведущие небуквенные/эмодзи `^[^\w#]+`; (2) ведущие хештеги,
    если дальше есть слово `^(?:#\S+\s+)+(?=\S)`; (3) приветствие
    (_GREETING_RE, ≤ 3 раз); (4) вводные префиксы (_strip_title_prefixes) —
    шаги 1–4 повторяются до трёх раз до стабилизации; (5) хвосты
    «в нашу команду…»/«для X компании» — не резать, если останется < 5
    символов; (6) хвостовая пунктуация `!.,:;-|` и пробелы; (7) заглавная
    для строчной кириллицы. Пусто или < 5 символов на выходе — поведение
    как раньше (возвращается исходная строка).
    """
    original = s
    s = (s or "").strip()
    if not s:
        return s
    for _pass in range(3):
        before = s
        s = re.sub(r"^[^\w#]+", "", s)                 # (1)
        s = re.sub(r"^(?:#\S+\s+)+(?=\S)", "", s)      # (2)
        for _g in range(3):                            # (3)
            stripped = _GREETING_RE.sub("", s, count=1)
            if stripped == s:
                break
            s = stripped
        s = _strip_title_prefixes(s).strip()            # (4)
        if s == before:
            break
    for rx in (_TAIL_TEAM_RE, _TAIL_COMPANY_RE):       # (5)
        m = rx.search(s)
        if m is None:
            continue
        rest = s[:m.start()].rstrip()
        if len(rest) >= 5:
            s = rest
    s = re.sub(r"[!.,:;|\-\s]+$", "", s)               # (6)
    first = s[:1]                                      # (7)
    if first and first.islower() and 0x0400 <= ord(first) <= 0x04FF:
        s = first.upper() + s[1:]
    if len(s.strip()) < 5:
        return original  # пусто/<5 — как раньше, без нормализации
    return s


def parse_vacancy_text(
    text: str,
    *,
    source: str = "manual",
    external_id: str = "",
    posted_at_iso: str = "",
    extra_blocklist: frozenset[str] = frozenset(),
) -> ParsedVacancy:
    """Собирает ParsedVacancy из произвольного текста. Не бросает исключений.

    extra_blocklist — юзернеймы, которые контактами не считаются (например,
    подпись собственного канала-источника).
    """
    lines = _clean_lines(text)
    body = "\n".join(lines)
    title, company, location = "", "", ""
    desc_lines = list(lines)

    # 1) явные метки «Поле: значение»
    for key, rx in _LABEL_RE.items():
        for i, ln in enumerate(desc_lines):
            m = rx.match(ln)
            if not m:
                continue
            val = m.group(1).strip()[:60]
            if key == "title" and not title:
                # v2.0 T2: нормализация значения метки на всех путях заголовка
                title = normalize_title_line(val)
            elif key == "company" and not company:
                company = val
            elif key == "location" and not location:
                location = val
            desc_lines[i] = ""
            break

    # 2) маркдаун-заголовок в исходной первой строке
    if not title:
        first_raw = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        m = _MD_TITLE_RE.match(first_raw)
        if m:
            # v2.0 T2: нормализация и на маркдаун-пути заголовка
            title = normalize_title_line(
                (m.group("b") or m.group("h") or "").strip())[:90]
            rest = (m.group("rest") or "").strip()
            for i, ln in enumerate(desc_lines):
                if ln.strip():
                    desc_lines[i] = rest
                    break

    # 2б) заголовок из первой содержательной строки (счётчики канала пропускаем)
    # v1.8 T1: строка-приветствие или строка-вводная тоже пропускаем —
    # иначе заголовком становится «Привет!» из первой строки
    if not title and desc_lines:
        for i, ln in enumerate(desc_lines):
            if not ln.strip():
                continue
            if is_counter_line(ln):
                desc_lines[i] = ""
                continue
            if _intro_only_line(ln):
                desc_lines[i] = ""
                continue
            if _is_header_like(ln):
                t, c = _split_title_company(ln)
                # v2.0 T2: нормализация заголовка из первой содержательной строки
                title, company = normalize_title_line(t) or title, c or company
                desc_lines[i] = ""
                if title.endswith(":"):
                    extra = list_items_after(desc_lines, i + 1)
                    if extra:
                        title = title.rstrip(": ") + ": " + extra
            break

    # 3) «в компанию X» / «Компания X ищет …» внутри текста
    if not company:
        m = _COMPANY_INLINE_RE.search(body)
        if m:
            company = (m.group(1) or m.group(2) or "").strip().rstrip(",.")[:80]

    if not title:
        # v2.0 T2: нормализация и на fallback-пути; строка-источник
        # заголовка обязана уходить из description (как на остальных путях)
        title = normalize_title_line(_fallback_title(lines)) or "Вакансия"
        if not company:
            # v1.8 T1: «Должность at Компания» — компания из fallback-заголовка
            t, c = _split_title_company(title)
            if c:
                title, company = t or title, c
        src = next((ln for ln in lines
                    if ln.strip() and not is_counter_line(ln)), "")
        if src:
            for i, ln in enumerate(desc_lines):
                if ln.strip() and ln == src:
                    desc_lines[i] = ""
                    break

    # v2.1 T8: формат считаем один раз — он нужен и detect_location;
    # локация из свободного текста — только если метки не было,
    # заданную меткой не перезаписываем (обрезка до 128 символов)
    work_format = detect_work_format(body)
    if not location:
        location = detect_location(body, work_format=work_format)[:128]

    grade = detect_grade(body, title)
    employment = ""
    for rx, canon in _EMPLOYMENT_TOKENS:
        if rx.search(body):
            employment = canon
            break

    description = "\n".join(desc_lines).strip() or body.strip()
    contacts = collect_contacts(body, blocklist=extra_blocklist)
    digest = zlib.crc32(body.encode("utf-8")) & 0xFFFFFFF

    return ParsedVacancy(
        source=source,
        external_id=external_id or f"manual:{digest:08x}",
        title=title.strip()[:90],
        company=company.strip()[:80],
        salary=parse_salary(body),
        work_format=work_format,
        employment=employment,
        grade=grade,
        location=location[:128],
        description=description,
        skills=_extract_skills(body, title),
        contacts=contacts,
        posted_at_iso=posted_at_iso or date.today().isoformat(),
    )


# ---------------------------------------------------------------- авто-детект

_ROLE_WORDS = re.compile(
    r"(?i)\b(?:"
    r"engineer|developer|manager|designer|analyst|architect|consultant|"
    r"specialist|administrator|coordinator|recruiter|mentor|"
    r"qa|devops|sre|intern|junior|middle|senior|lead|principal|"
    r"инженер|разработчик|менеджер|дизайнер|аналитик|архитектор|специалист|"
    r"администратор|координатор|консультант|наставник|рекрутер|директор|"
    r"руководитель|должность|вакан(?:сия|ции)|position|vacancy|hiring"
    r")\b")
_FORMAT_WORDS = re.compile(r"(?i)(удал[её]н|гибрид|офис|remote|hybrid|onsite|on-site)")
_LABEL_WORDS = re.compile(
    r"(?i)(должность|position|компани[ия]|company|зарплата|salary|вилка|зп\b|"
    r"доход|опыт\s|experience|стек|stack|навыки|обязанности|требования|условия|"
    r"оформление|график|занятость)")
_SEEKER_WORDS = re.compile(
    r"(?i)\b(?:ищу\s+(?:работу|вакансию|проект)|(?:мо[её]|сво[её])\s+резюме|"
    r"резюме\s+(?:в|ниже)|my\s+(?:cv|resume)|"
    r"рассматриваю\s+(?:вакансии|предложения)|open\s+to\s+work)\b")
AUTOCARD_MIN_CHARS = 80

# Признаки закрытой вакансии (A5): такой пост — не вакансия.
# v2.1 T3: старая альтернатива «|не\s+актуальн\w*» была слишком широкой —
# пост «…Если вакансия вам не актуальна — перешлите друзьям» отбрасывался
# как закрытый. Теперь «не актуальна» считается закрытостью только рядом
# со словом вакансия/позиция/набор, а вежливые обороты «если вакансия
# вам не актуальна» (ru) / «if» / «когда» отрезаются негативными
# просмотрами назад.
_CLOSED_RE = re.compile(
    r"(?i)(?<!если\s)(?<!если\sвам\s)(?<!if\s)(?<!когда\s)"
    r"(?:вакансия|позиция|набор)\s+(?:уже\s+)?(?:закрыт\w*|закрылас\w+|заполнен\w*|неактуальн\w*|не\s+актуальн\w*)"
    r"|закрыли\s+(?:вакансию|позицию)"
    r"|(?:position|vacancy|role)\s+(?:is\s+)?(?:now\s+)?(?:closed|filled)"
    r"|no\s+longer\s+(?:hiring|available|accepting)"
    r"|нашли\s+(?:сотрудника|кандидата)")


def looks_like_digest_post(text: str) -> bool:
    """Пост-список вакансий (дайджест канала): в тексте не меньше трёх
    РАЗНЫХ личных контактов (регистр не важен). Такая простыня — не одна
    вакансия, а каталог: как вакансия она теряет смысл (3 контакта,
    3 должности в одной карточке)."""
    values = {c.value.lower() for c in collect_contacts(text or "") if c.is_personal}
    return len(values) >= 3


def looks_like_vacancy(text: str) -> bool:
    """Похоже ли сообщение на вакансию (для авто-детекта постов каналов).

    Порог — 3 маяка, зарплата и TG-контакт весят по 2. Закрытые вакансии
    (A5, _CLOSED_RE) и посты-списки с тремя и более контактами
    (looks_like_digest_post) вакансиями не считаются.
    """
    if not text:
        return False
    body = text.strip()
    if len(body) < AUTOCARD_MIN_CHARS:
        return False
    if _SEEKER_WORDS.search(body):
        return False
    if _CLOSED_RE.search(body):
        return False
    if looks_like_digest_post(body):
        return False
    score = 0
    if parse_salary(body):
        score += 2
    if MENTION_RE.search(body) or TELEGRAM_LINK_RE.search(body):
        score += 2
    if _ROLE_WORDS.search(body):
        score += 1
    if _FORMAT_WORDS.search(body):
        score += 1
    if _LABEL_WORDS.search(body):
        score += 1
    return score >= 3


# ---------------------------------------------------------------- закрытие

# F3: маркеры «вакансия закрыта» в ОТРЕДАКТИРОВАННОМ посте канала/чата.
# t.me/s и Bot API отдают посты в текущем виде, id не меняется: если автор
# отредактировал пост-вакансию на «закрыто», вакансия в БД жила до TTL —
# кандидаты получали мёртвую вакансию. Воркер проверяет старые посты
# каналов на проходах, бот — правки сообщений чатов-источников.
CLOSED_MARKERS = (
    "вакансия закрыта", "вакансия закрылась", "вакансия заполнена",
    "вакансия неактуальна", "вакансия не актуальна", "уже не актуальна",
    "позиция закрыта", "позиция заполнена",
    "вакансия filled", "vacancy closed", "vacancy filled",
    "position closed", "position filled",
)


def post_is_closed(text: str) -> bool:
    """Похоже ли содержимое поста на «вакансия закрыта» (lower в Python —
    не LIKE: SQLite- lower() кириллицу не понимает, тут это не важно)."""
    t = (text or "").lower()
    return any(m in t for m in CLOSED_MARKERS)
