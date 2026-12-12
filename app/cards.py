"""Карточки вакансий и кандидатов — дизайн-язык проекта А в Telegram-HTML.

«Панельная» глубина без CSS: blockquote (факты, контакт рекрутера),
<blockquote expandable> (полное описание — сколько влезло), 💵 зарплата
якорем для глаза, одна акцентная кнопка действия + ряд ❤️/🚩. Автобюджет
длины: описание — единственная переменная часть, при переборе 4096
видимых символов ужмём и пересоберём (1–2 итерации).
"""
from __future__ import annotations

import html as html_mod
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .models import CandidateProfile, Vacancy
from .parsing import GRADE_TITLES, clean_title
from .roles import ROLES_BY_SLUG

E = html_mod.escape

CLASSIC_TEXT_LIMIT = 4096
EXPANDABLE_MIN_CHARS = 300  # длиннее — сворачиваемая цитата (B10)
_TAG_RE = re.compile(r"<[^>]+>")
_MSK = ZoneInfo("Europe/Moscow")  # «сегодня/вчера» — календарные дни МСК


def _visible_len(html_text: str) -> int:
    return len(html_mod.unescape(_TAG_RE.sub("", html_text or "")))


def _fmt_when(dt: datetime | None, now: datetime | None = None) -> str:
    """Живая дата вместо «08.12.2026» (v2.5): сегодня / вчера / N дней
    назад, старше недели — календарная дата. posted_at — наивный UTC
    (models.utcnow), границы суток — по МСК, как у дневных счётчиков.
    """
    if not dt:
        return ""
    posted = dt.replace(tzinfo=timezone.utc).astimezone(_MSK)
    now = now or datetime.now(_MSK)
    days = (now.date() - posted.date()).days
    if days <= 0:
        return "сегодня"
    if days == 1:
        return "вчера"
    if days < 7:
        n = days % 100
        word = "день" if days == 1 else ("дня" if 2 <= days % 10 <= 4 and not 12 <= n <= 14 else "дней")
        return f"{days} {word} назад"
    return dt.strftime("%d.%m.%Y")


def _source_badge(v: Vacancy) -> str:
    """Бейдж происхождения вакансии (v2.5): спарсена из канала / каталог
    hirify / размещена рекрутером. Пустой источник — без бейджа."""
    s = v.source or ""
    if s.startswith("channel:"):
        return f"📡 @{s.split(':', 1)[1]}"
    if s == "hirify":
        return "🔗 hirify"
    if s == "recruiter" or v.author_user_id:
        return "🧑‍💼 рекрутер"
    return ""


def vacancy_match_hint(cand, v: Vacancy) -> str:
    """Строка «почему эта карточка у вас» (v2.5) для мгновенной доставки.

    Честный отчёт о совпадении: общие роли (до трёх, дальше «+») и грейд
    вакансии; совпадений по ролям нет (want_all) — общий повод. Тексты —
    из словаря ролей/грейдов, не из пользовательского ввода."""
    vac_roles = set(v.roles or [])
    shared = [ROLES_BY_SLUG[r].title for r in (cand.roles or [])
              if r in vac_roles and r in ROLES_BY_SLUG]
    parts: list[str] = []
    if shared:
        txt = " · ".join(shared[:3])
        if len(shared) > 3:
            txt += " +"
        parts.append(txt)
    if v.grade in GRADE_TITLES:
        parts.append(GRADE_TITLES[v.grade])
    if parts:
        return "🎯 Подошло вам: " + " · ".join(parts)
    return "🎯 Свежая вакансия под ваш профиль"


def _body_html(text: str) -> str:
    """Тело описания (B10): короткое — обычным текстом, длиннее 300
    символов — одним <blockquote expandable> без дублирующего teaser'а."""
    if not text:
        return ""
    if len(text) > EXPANDABLE_MIN_CHARS:
        return f"<blockquote expandable>{E(text)}</blockquote>"
    return E(text)


def _desc(text: str, limit: int) -> str:
    text = (text or "").strip()
    if not text or limit <= 0:
        return ""
    if len(text) > limit:
        cut = text[:limit]
        nl = cut.rfind("\n")
        if nl > limit // 2:
            cut = cut[:nl]
        text = cut.rstrip() + " …"
    return text


# ---------------------------------------------------------------- вакансия


def _vac_head(v: Vacancy) -> list[str]:
    head: list[str] = []
    if v.company:
        head.append(f"<b>{E(v.company)}</b>")
    return head


def _vac_facts(v: Vacancy) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    if v.work_format:
        rows.append(("Формат", E(v.work_format)))
    if v.location:
        rows.append(("Локация", E(v.location)))
    if v.employment:
        rows.append(("Занятость", E(v.employment)))
    if v.grade:
        rows.append(("Уровень", GRADE_TITLES.get(v.grade, E(v.grade))))
    if v.skills:
        rows.append(("Навыки", E(" · ".join(v.skills[:7]))))
    return rows


def vacancy_card_html(v: Vacancy, likes: int = 0, desc_limit: int | None = None,
                      max_len: int = CLASSIC_TEXT_LIMIT,
                      match_hint: str | None = None) -> str:
    """HTML-карточка вакансии. max_len — видимый потолок (у moderation-карточки
    он меньше: строка источника дописывается после ужатия). match_hint —
    лента «🎯 Подошло вам: …» первой строкой (мгновенная доставка)."""
    limit = 2600 if desc_limit is None else desc_limit
    text = _vacancy_impl(v, likes, limit, match_hint)
    if desc_limit is None:
        while _visible_len(text) > max_len and limit > 200:
            visible = _visible_len(text)
            limit = max(200, int(limit * (max_len / visible) * 0.97))
            text = _vacancy_impl(v, likes, limit, match_hint)
    return text


def _vacancy_impl(v: Vacancy, likes: int, desc_limit: int,
                  match_hint: str | None = None) -> str:
    lines: list[str] = []

    if match_hint:
        lines.append(f"<i>{E(match_hint)}</i>")
    lines.append(f"<b>{E(clean_title(v.title) or 'Вакансия')}</b>")
    head = _vac_head(v)
    if head:
        lines.append(" · ".join(head))
    if v.salary:
        lines.append(f"💵 <b>{E(v.salary)}</b>")

    rows = _vac_facts(v)
    if rows:
        lines.append("<blockquote>" + "\n".join(f"{lbl} — {val}" for lbl, val in rows) + "</blockquote>")

    full = _desc(v.description, desc_limit)
    if full:
        lines.append(_body_html(full))

    if v.contact_kind == "channel":
        lines.append(
            f"👤 Канал рекрутера — <b>{E(v.contact_display)}</b> · "
            f'<a href="{E(v.contact_url, quote=True)}">открыть пост с контактами</a>'
        )
    elif v.contact_kind == "username":
        panel = (
            f"👤 Рекрутер — <b>{E(v.contact_display)}</b> · "
            f'<a href="{E(v.contact_url, quote=True)}">написать в Telegram</a>'
        )
        extra = v.extra_contacts or []
        if extra:
            panel += "\nЕщё: " + " · ".join(
                f'<a href="{E(c.get("url", ""), quote=True)}">{E(c.get("display", ""))}</a>'
                for c in extra[:4]
            )
        lines.append("<blockquote>" + panel + "</blockquote>")
    elif v.contact_kind == "user_id":
        lines.append("<blockquote>👤 <b>Прямой контакт рекрутера</b> — кнопка ниже откроет чат</blockquote>")

    footer_bits = []
    badge = _source_badge(v)
    if badge:
        footer_bits.append(badge)
    if v.posted_at:
        footer_bits.append(f"📅 {_fmt_when(v.posted_at)}")
    if likes > 0:
        footer_bits.append(f"❤️ {likes}")
    if v.url:
        # v1.5: ссылка на оригинал — кандидат может проверить источник
        # (воркер теперь ставит t.me/<канал>/<пост> для постов каналов)
        footer_bits.append(f'<a href="{E(v.url, quote=True)}">оригинал</a>')
    if footer_bits:
        lines.append(f"<i>{' · '.join(footer_bits)}</i>")
    return "\n\n".join(lines)


# ---------------------------------------------------------------- кандидат


def candidate_card_caption(c: CandidateProfile, likes: int = 0) -> str:
    """Подпись к фото (или самостоятельный текст) карточки кандидата."""
    lines: list[str] = []
    lines.append(f"<b>{E(c.display_name)} — {E(c.title or 'Специалист')}</b>")

    facts: list[str] = []
    if c.levels:
        facts.append(" · ".join(GRADE_TITLES.get(g, g) for g in c.levels))
    role_titles = [ROLES_BY_SLUG[r].title for r in (c.roles or []) if r in ROLES_BY_SLUG]
    if role_titles:
        facts.append(E(" · ".join(role_titles[:4])))
    if c.country:
        facts.append(f"📍 {E(c.country)}")
    if facts:
        lines.append("<blockquote>" + "\n".join(facts) + "</blockquote>")

    about = _desc(c.about, 1200)
    if about:
        lines.append(_body_html(about))

    if c.links:
        lines.append(f"🔗 {E(c.links)}")

    footer = [f"❤️ {likes}"] if likes > 0 else []
    if footer:
        lines.append(f"<i>{' · '.join(footer)}</i>")
    return "\n\n".join(lines)
