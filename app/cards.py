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
from datetime import datetime

from .models import CandidateProfile, Vacancy
from .parsing import GRADE_TITLES, clean_title
from .roles import ROLES_BY_SLUG

E = html_mod.escape

CLASSIC_TEXT_LIMIT = 4096
_TAG_RE = re.compile(r"<[^>]+>")


def _visible_len(html_text: str) -> int:
    return len(html_mod.unescape(_TAG_RE.sub("", html_text or "")))


def _fmt_date(dt: datetime | None) -> str:
    if not dt:
        return ""
    return dt.strftime("%d.%m.%Y")


def _teaser(text: str, maxlen: int = 220) -> str:
    text = (text or "").strip()
    if not text:
        return ""
    first = text.split("\n\n", 1)[0].strip()
    if len(first) <= maxlen:
        return first
    cut = first[:maxlen]
    dot = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if dot > maxlen // 2:
        cut = cut[: dot + 1]
    return cut.rstrip(" ,;:-") + "…"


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
                      max_len: int = CLASSIC_TEXT_LIMIT) -> str:
    """HTML-карточка вакансии. max_len — видимый потолок (у moderation-карточки
    он меньше: строка источника дописывается после ужатия)."""
    limit = 2600 if desc_limit is None else desc_limit
    text = _vacancy_impl(v, likes, limit)
    if desc_limit is None:
        while _visible_len(text) > max_len and limit > 200:
            visible = _visible_len(text)
            limit = max(200, int(limit * (max_len / visible) * 0.97))
            text = _vacancy_impl(v, likes, limit)
    return text


def _vacancy_impl(v: Vacancy, likes: int, desc_limit: int) -> str:
    lines: list[str] = []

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
        teaser = _teaser(full)
        esc = E(full)
        if teaser and teaser != full and len(full) > len(teaser) + 80:
            lines.append(E(teaser))
            lines.append(f"<blockquote expandable>{esc}</blockquote>")
        else:
            lines.append(esc)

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
    if v.posted_at:
        footer_bits.append(f"опубликовано {_fmt_date(v.posted_at)}")
    if likes > 0:
        footer_bits.append(f"❤️ {likes}")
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
        teaser = _teaser(about)
        esc = E(about)
        if teaser and teaser != about and len(about) > len(teaser) + 80:
            lines.append(E(teaser))
            lines.append(f"<blockquote expandable>{esc}</blockquote>")
        else:
            lines.append(esc)

    if c.links:
        lines.append(f"🔗 {E(c.links)}")

    footer = [f"❤️ {likes}"] if likes > 0 else []
    if footer:
        lines.append(f"<i>{' · '.join(footer)}</i>")
    return "\n\n".join(lines)
