"""Инлайн-клавиатуры OpenToWork. Callback-данные короткие (лимит 64 байта)."""
from __future__ import annotations

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .roles import ROLES

ROLES_PER_PAGE = 12


def _kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def url(text: str, url_: str, style: str | None = None) -> InlineKeyboardButton:
    kwargs = {"text": text, "url": url_}
    if style:
        kwargs["style"] = style  # Bot API 9.4+: акцентная кнопка
    return InlineKeyboardButton(**kwargs)


def cb(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


# ---------------------------------------------------------------- гейт / верификация


def gate_kb(channel: str, chat: str) -> InlineKeyboardMarkup:
    return _kb([
        [url("📌 Канал с вакансиями", f"https://t.me/{channel}")],
        [url("💬 Чат сообщества", f"https://t.me/{chat}")],
        [cb("✅ Проверить подписку", "gate:check")],
    ])


def verify_retry_kb() -> InlineKeyboardMarkup:
    return _kb([[cb("🔄 Попробовать снова", "verify:retry")]])


def skip_kb(data: str) -> InlineKeyboardMarkup:
    """Кнопка «Пропустить» для необязательных шагов визардов (/skip — алиас)."""
    return _kb([[cb("⏭ Пропустить", data)]])


# ---------------------------------------------------------------- роли


def role_choice_kb() -> InlineKeyboardMarkup:
    return _kb([
        [cb("👤 Кандидат — ищу работу", "role:cand")],
        [cb("🧑‍💼 Рекрутер — ищу людей", "role:rec")],
        [cb("👥 Оба профиля", "role:both")],
    ])


def roles_kb(page: int, selected: set[str]) -> InlineKeyboardMarkup:
    """Мультивыбор ролей с пагинацией; selected — слаги с галочками."""
    total_pages = (len(ROLES) + ROLES_PER_PAGE - 1) // ROLES_PER_PAGE
    page = max(0, min(page, total_pages - 1))
    chunk = ROLES[page * ROLES_PER_PAGE:(page + 1) * ROLES_PER_PAGE]
    rows = [
        [cb(("✓ " if r.slug in selected else "") + r.title, f"cr:{r.slug}:{page}")]
        for r in chunk
    ]
    nav = []
    if page > 0:
        nav.append(cb("‹", f"crp:{page - 1}"))
    nav.append(cb(f"· {page + 1}/{total_pages} ·", "crp:noop"))
    if page < total_pages - 1:
        nav.append(cb("›", f"crp:{page + 1}"))
    rows.append(nav)
    rows.append([cb("✔️ Готово", "crdone")])
    return _kb(rows)


def levels_kb(selected: set[str]) -> InlineKeyboardMarkup:
    from .parsing import GRADE_TITLES
    rows = []
    row = []
    for code, title in GRADE_TITLES.items():
        row.append(cb(("✓ " if code in selected else "") + title, f"lv:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([cb("✔️ Готово", "lvdone")])
    return _kb(rows)


def freq_kb() -> InlineKeyboardMarkup:
    return _kb([
        [cb("⚡ Сразу, как только появится", "fq:instant")],
        [cb("📅 Раз в день (дайджест)", "fq:daily")],
        [cb("🗓 Раз в неделю", "fq:weekly")],
    ])


# ---------------------------------------------------------------- карточки


def vacancy_full_kb(contact_url: str, contact_kind: str, vacancy_id: int,
                    likes: int, liked: bool = False) -> InlineKeyboardMarkup:
    """Карточка вакансии: акцентная кнопка контакта + ряд ❤️/🚩."""
    if contact_url and contact_kind == "channel":
        rows = [[url("✉️ Открыть контакт (пост в канале)", contact_url, style="primary")]]
    elif contact_url:
        rows = [[url("✉️ Написать рекрутеру", contact_url, style="primary")]]
    else:
        rows = []
    rows.extend(vacancy_actions_kb(vacancy_id, likes, liked).inline_keyboard)
    return _kb(rows)


def vacancy_actions_kb(vacancy_id: int, likes: int, liked: bool = False) -> InlineKeyboardMarkup:
    heart = ("❤️" if liked else "🤍") + (f" {likes}" if likes else "")
    return _kb([
        [cb(heart, f"like:v:{vacancy_id}"), cb("🚩 Репорт", f"report:v:{vacancy_id}")],
    ])


def candidate_actions_kb(candidate_id: int, contact_url: str, likes: int,
                         liked: bool = False, has_cv: bool = True,
                         self_view: bool = False) -> InlineKeyboardMarkup:
    rows = []
    if contact_url and not self_view:
        rows.append([url("✉️ Написать кандидату", contact_url, style="primary")])
    heart = ("❤️" if liked else "🤍") + (f" {likes}" if likes else "")
    actions = [cb(heart, f"liker:{candidate_id}")]
    if has_cv and not self_view:
        actions.append(cb("📄 CV", f"cv:{candidate_id}"))
    if not self_view:
        actions.append(cb("🚩", f"report:r:{candidate_id}"))
    rows.append(actions)
    return _kb(rows)


REPORT_REASONS = {
    "spam": "Спам / реклама",
    "scam": "Мошенничество",
    "dead": "Контакт не отвечает",
    "other": "Другое",
}


def report_reasons_kb(kind: str, target_id: int) -> InlineKeyboardMarkup:
    rows = [[cb(text, f"rep{kind}:{target_id}:{code}")]
            for code, text in REPORT_REASONS.items()]
    return _kb(rows)


# ---------------------------------------------------------------- меню


def candidate_menu_kb(want_all: bool) -> InlineKeyboardMarkup:
    return _kb([
        [cb("🔎 Вакансии за неделю", "vac:0")],
        [cb("🌐 Все вакансии" if not want_all else "🎯 Только по моим ролям", "wantall:toggle"),
         cb("⚙️ Настройки", "settings:open")],
        [cb("👤 Моя карточка", "profile:view")],
    ])


def recruiter_menu_kb() -> InlineKeyboardMarkup:
    return _kb([
        [cb("📋 Разместить вакансию", "post:start")],
        [cb("🔎 Поиск кандидатов", "search:start")],
        [cb("⭐ Избранное", "fav:0"), cb("📂 Мои вакансии", "myvac:open")],
    ])


def main_menu_kb(is_admin: bool) -> InlineKeyboardMarkup:
    rows = [
        [cb("🔎 Вакансии", "vac:0"), cb("🔎 Кандидаты", "search:start")],
        [cb("👤 Профиль", "profile:view"), cb("⚙️ Настройки", "settings:open")],
        [cb("🔄 Сменить роль", "role:switch")],
    ]
    if is_admin:
        rows.append([cb("🛡 Админ-панель", "adm:panel")])
    return _kb(rows)


def settings_kb(active: bool, want_all: bool, is_recruiter: bool) -> InlineKeyboardMarkup:
    rows = [
        [cb("🎭 Роли и уровень", "settings:roles")],
        [cb("📩 Периодичность", "settings:freq")],
        [cb("🌐 Все вакансии: ВКЛ" if want_all else "🌐 Все вакансии: ВЫКЛ", "wantall:toggle")],
        [cb("😴 Деактивировать профиль" if active else "🟢 Активировать профиль",
             "deact:toggle")],
        [cb("⬅️ В меню", "menu:main")],
    ]
    return _kb(rows)


# ---------------------------------------------------------------- поиск / пагинация


def search_filters_kb() -> InlineKeyboardMarkup:
    return _kb([
        [cb("🎭 Фильтр по роли", "sf:role")],
        [cb("🎓 Фильтр по уровню", "sf:level")],
        [cb("📸 Только с фото", "sf:photo")],
        [cb("⬅️ Без фильтров", "sf:reset")],
    ])


def pager_kb(prefix: str, offset: int, page_size: int, total: int) -> InlineKeyboardMarkup:
    """Пагинация: prefix — 'vac'/'spg'/'fav' и т.п., offset — текущий сдвиг."""
    rows = []
    left = cb("‹ Назад", f"{prefix}:{max(0, offset - page_size)}") if offset > 0 else None
    right = (cb("Ещё ›", f"{prefix}:{offset + page_size}")
             if offset + page_size < total else None)
    if left or right:
        row = [b for b in (left, right) if b]
        rows.append(row)
    return _kb(rows)


# ---------------------------------------------------------------- вакансия (визард рекрутера)


def format_kb() -> InlineKeyboardMarkup:
    return _kb([
        [cb("Remote / удалённо", "vfm:Remote"), cb("Hybrid", "vfm:Hybrid")],
        [cb("Офис", "vfm:Onsite"), cb("Global Remote", "vfm:Global Remote")],
        [cb("Не указывать", "vfm:skip")],
    ])


def vac_level_kb() -> InlineKeyboardMarkup:
    from .parsing import GRADE_TITLES
    rows = []
    row = []
    for code, title in GRADE_TITLES.items():
        row.append(cb(title, f"vlv:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([cb("Не важно", "vlv:skip")])
    return _kb(rows)


# ---------------------------------------------------------------- админ


def admin_panel_kb() -> InlineKeyboardMarkup:
    return _kb([
        [cb("📊 Статистика", "adm:stats")],
        [cb("📣 Рассылка", "adm:broadcast")],
        [cb("📺 Каналы парсинга", "adm:channels")],
        [cb("🚩 Репорты", "adm:reports")],
        [cb("⬅️ В меню", "menu:main")],
    ])


def broadcast_target_kb() -> InlineKeyboardMarkup:
    return _kb([
        [cb("👥 Всем", "bc:all")],
        [cb("👤 Кандидатам", "bc:cand")],
        [cb("🧑‍💼 Рекрутерам", "bc:rec")],
        [cb("✖️ Отмена", "bc:cancel")],
    ])


def broadcast_confirm_kb() -> InlineKeyboardMarkup:
    return _kb([
        [cb("🚀 Запустить", "bc:go"), cb("✖️ Отмена", "bc:cancel")],
    ])


# ---------------------------------------------------------------- предложка


def moderation_kb(vacancy_id: int) -> InlineKeyboardMarkup:
    return _kb([
        [cb("✅ Одобрить", f"mod:{vacancy_id}:ok", ),
         cb("❌ Отклонить", f"mod:{vacancy_id}:no")],
    ])
