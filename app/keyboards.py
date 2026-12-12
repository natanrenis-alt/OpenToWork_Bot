"""Инлайн-клавиатуры OpenToWork. Callback-данные короткие (лимит 64 байта)."""
from __future__ import annotations

from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton,
    ReplyKeyboardMarkup,
)

from . import texts
from .roles import FORMAT_TITLES, ROLES

ROLES_PER_PAGE = 12


def _kb(rows: list[list[InlineKeyboardButton]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[r for r in rows if r])


def url(text: str, url_: str, style: str | None = None) -> InlineKeyboardButton:
    kwargs = {"text": text, "url": url_}
    if style:
        kwargs["style"] = style  # Bot API 9.4+: акцентная кнопка
    return InlineKeyboardButton(**kwargs)


def cb(text: str, data: str, style: str | None = None) -> InlineKeyboardButton:
    """Callback-кнопка; style — акцент (Bot API 9.4+, как у url()).

    v2.5: акцент («primary») получают только точки конверсии — гейт,
    отклик, приглашение; остальные кнопки остаются нейтральными."""
    kwargs = {"text": text, "callback_data": data}
    if style:
        kwargs["style"] = style
    return InlineKeyboardButton(**kwargs)


# ---------------------------------------------------------------- гейт / верификация


def gate_kb(channel: str, chat: str) -> InlineKeyboardMarkup:
    return _kb([
        [url("📌 Канал с вакансиями", f"https://t.me/{channel}")],
        [url("💬 Чат сообщества", f"https://t.me/{chat}")],
        [cb("✅ Проверить подписку", "gate:check", style="primary")],
    ])


def verify_retry_kb() -> InlineKeyboardMarkup:
    return _kb([[cb("🔄 Попробовать снова", "verify:retry")]])


def skip_kb(data: str) -> InlineKeyboardMarkup:
    """Кнопка «Пропустить» для необязательных шагов визардов (/skip — алиас)."""
    return _kb([[cb("⏭ Пропустить", data)]])


def cand_cv_step_kb() -> InlineKeyboardMarkup:
    """v1.9 T6: шаг CV — быстрый путь. Одна кнопка пропускает только CV,
    вторая сразу CV + ссылки + фото (в конец визарда, к выбору ролей)."""
    return _kb([
        [cb("⏭ Пропустить", "skip:cand_cv")],
        [cb("⏩ Пропустить CV, ссылки и фото", "skip:cand_optional")],
    ])


def cand_name_tg_kb(first_name: str) -> InlineKeyboardMarkup:
    """C2: кнопка «Я — <имя из Telegram>» на шаге имени кандидата —
    пропускает ручной ввод."""
    name = (first_name or "").strip()[:40]
    if not name:
        return _kb([])
    return _kb([[cb(f"✅ Я — {name}", "cand_name:tg")]])


def cand_extra_offer_kb() -> InlineKeyboardMarkup:
    """v2.2 T5: предложение дополнить анкету после первой подборки."""
    return _kb([
        [cb(texts.CAND_EXTRA_BTN, "cand_extra:start")],
        [cb(texts.CAND_EXTRA_LATER_BTN, "cand_extra:later")],
    ])


def cand_extra_step_kb(skip_data: str,
                        second_skip: str | None = None) -> InlineKeyboardMarkup:
    """v2.2 T5: экран шага дополнения анкеты — «Пропустить» + «Завершить
    позже»; на шаге CV ещё и быстрый путь «Пропустить CV, ссылки и фото»
    (прыжок сразу к стране)."""
    rows = [[cb("⏭ Пропустить", skip_data),
             cb("⏹ Завершить позже", "cand_extra:later")]]
    if second_skip:
        rows.append([cb("⏩ Пропустить CV, ссылки и фото", second_skip)])
    return _kb(rows)


# v2.2 T7: выбор страны в анкете — топ-8 кнопками + «Другая» текстом
GEO_TOP_COUNTRIES: tuple[tuple[str, str], ...] = (
    ("🇷🇺 Россия", "ru"),
    ("🇺🇦 Украина", "ua"),
    ("🇧🇾 Беларусь", "by"),
    ("🇰🇿 Казахстан", "kz"),
    ("🇬🇪 Грузия", "ge"),
    ("🇨🇾 Кипр", "cy"),
    ("🇷🇸 Сербия", "rs"),
    ("🇹🇷 Турция", "tr"),
)
# код → имя, которое пишется в анкету (без флага)
GEO_COUNTRY_NAMES: dict[str, str] = {
    "ru": "Россия", "ua": "Украина", "by": "Беларусь", "kz": "Казахстан",
    "ge": "Грузия", "cy": "Кипр", "rs": "Сербия", "tr": "Турция",
}


def country_kb() -> InlineKeyboardMarkup:
    """v2.2 T7: шаг страны анкеты — топ-8 стран кнопками (сразу финал),
    «Другая» — ввод текстом, «Пропустить»/«Завершить позже» — как на
    остальных шагах дополнения анкеты."""
    rows = [[cb(name, f"cgeo:{code}")
             for name, code in GEO_TOP_COUNTRIES[i:i + 2]]
            for i in range(0, len(GEO_TOP_COUNTRIES), 2)]
    rows.append([cb("🌍 Другая страна", "cgeo:other")])
    rows.append([cb("⏭ Пропустить", "skip:cand_country"),
                 cb("⏹ Завершить позже", "cand_extra:later")])
    return _kb(rows)


def subs_kb(queries: list[tuple[int, str]]) -> InlineKeyboardMarkup:
    """v2.2 T8: экран «Мои подписки» — запрос и корзина у каждой строки
    (ss:del:<id>); текст запроса — нерабочая кнопка-ярлык (ss:noop)."""
    rows = [[cb("🗑", f"ss:del:{sid}"), cb(query[:40], "ss:noop")]
            for sid, query in queries]
    rows.append([cb("⬅️ В меню", "menu:main")])
    return _kb(rows)


def consent_kb() -> InlineKeyboardMarkup:
    """Согласие на обработку данных (T5): первый шаг визарда кандидата,
    до ввода любых персональных данных."""
    return _kb([
        [cb("✅ Согласен, продолжить", "cand_consent:yes")],
        [cb("❌ Отмена", "cand_consent:no")],
    ])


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
                    likes: int, liked: bool = False,
                    can_apply: bool = False) -> InlineKeyboardMarkup:
    """Карточка вакансии: акцентная кнопка контакта + ряд ❤️/🚩.

    v1.4: can_apply — вакансия от рекрутера (author_user_id), первым
    рядом кнопка «📨 Откликнуться» (apply:<id>). У канальных/hirify
    вакансий контакты внешние — кнопки нет."""
    rows = []
    if can_apply:
        rows.append([cb("📨 Откликнуться", f"apply:{vacancy_id}")])
    if contact_url and contact_kind == "channel":
        rows.append([url("✉️ Открыть контакт (пост в канале)", contact_url, style="primary")])
    elif contact_url:
        rows.append([url("✉️ Написать рекрутеру", contact_url, style="primary")])
    rows.extend(vacancy_actions_kb(vacancy_id, likes, liked).inline_keyboard)
    return _kb(rows)


def vacancy_actions_kb(vacancy_id: int, likes: int, liked: bool = False) -> InlineKeyboardMarkup:
    heart = ("❤️" if liked else "🤍") + (f" {likes}" if likes else "")
    return _kb([
        [cb(heart, f"like:v:{vacancy_id}"), cb("🚩 Репорт", f"report:v:{vacancy_id}")],
    ])


def apply_confirm_kb(vacancy_id: int) -> InlineKeyboardMarkup:
    """v1.4: подтверждение отклика — отправить анкету или отменить."""
    return _kb([
        [cb("✅ Отправить", f"apply_ok:{vacancy_id}", style="primary")],
        [cb("❌ Отмена", "apply_no")],
    ])


def application_decision_kb(vacancy_id: int, user_id: int) -> InlineKeyboardMarkup:
    """v1.8 T6: кнопки решения по отклику — в уведомлении рекрутеру и в
    списке откликов. callback_data «appl:inv:<vid>:<uid>» ≈ 30 байт."""
    return _kb([
        [cb("✅ Пригласить", f"appl:inv:{vacancy_id}:{user_id}", style="primary"),
         cb("❌ Отказать", f"appl:dec:{vacancy_id}:{user_id}")],
    ])


def candidate_actions_kb(candidate_id: int, contact_url: str, likes: int,
                         liked: bool = False, has_cv: bool = True,
                         self_view: bool = False,
                         has_video: bool = False) -> InlineKeyboardMarkup:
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
    if has_video:
        # фото и видео не влезают в одно сообщение — видео отдельной кнопкой
        rows.append([cb(texts.VIDEO_BTN, f"vid:{candidate_id}")])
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


def report_action_kb(kind: str, report_id: int) -> InlineKeyboardMarkup:
    """Кнопки на алерте репорта в предложке: скрыть цель или отклонить жалобу.

    kind: 'v' — вакансия (rpv:...), 'r' — анкета (rpr:...).
    """
    if kind == "v":
        return _kb([
            [cb("🚫 Скрыть вакансию", f"rpv:{report_id}:hide")],
            [cb("✅ Отклонить жалобу", f"rpv:{report_id}:dismiss")],
        ])
    return _kb([
        [cb("🚫 Скрыть анкету", f"rpr:{report_id}:hide")],
        [cb("✅ Отклонить жалобу", f"rpr:{report_id}:dismiss")],
    ])


def autohide_kb(vacancy_id: int) -> InlineKeyboardMarkup:
    """B7: кнопки на алерте об автоскрытии вакансии по жалобам — вернуть в
    публикацию (rest:) или оставить скрытой (keep:)."""
    return _kb([
        [cb("↩️ Вернуть в публикацию", f"rest:{vacancy_id}")],
        [cb("🗑 Оставить скрытой", f"keep:{vacancy_id}")],
    ])


def edit_profile_kb(has_cand: bool, has_rec: bool) -> InlineKeyboardMarkup:
    """Меню редактирования существующего профиля (без перезапуска визарда)."""
    rows = [[cb("👤 Профиль", "profile:view")]]
    if has_cand:
        rows.append([cb("🎭 Роли и уровень", "settings:roles")])
        rows.append([cb("📩 Периодичность", "settings:freq")])
    rows.append([cb("⬅️ В меню", "menu:main")])
    return _kb(rows)


def profile_edit_kb(has_cand: bool, has_rec: bool,
                    has_contact: bool = True,
                    cand_needs_fill: bool = False) -> InlineKeyboardMarkup:
    """Редактирование полей профилей (B1): по кнопке на поле.

    Кандидат: имя, должность, о себе, CV, ссылки, фото/видео, страна,
    контакт + роли/периодичность + удаление. Рекрутер: имя, компания,
    о себе, контакт + удаление. Вакансии рекрутера при удалении профиля
    не трогаются.

    v2.2 T5: cand_needs_fill — быстрый старт пройден, но анкета пустая
    (нет должности и «о себе»): первой кнопкой «Заполнить анкету» —
    в_flow дополнения."""
    rows: list[list[InlineKeyboardButton]] = []
    if has_cand:
        if cand_needs_fill:
            rows.append([cb("📝 Заполнить анкету", "cand_extra:start")])
        rows.append([cb("✏️ Имя", "pe:c:name"), cb("💼 Должность", "pe:c:title")])
        rows.append([cb("📝 О себе", "pe:c:about"), cb("📄 CV", "pe:c:cv")])
        rows.append([cb("🔗 Ссылки", "pe:c:links"), cb("📸 Фото/видео", "pe:c:media")])
        rows.append([cb("🌍 Страна", "pe:c:country"),
                     cb("✉️ Указать контакт" if not has_contact
                        else "✉️ Контакт", "pe:c:contact")])
        rows.append([cb("🎭 Роли и уровень", "settings:roles"),
                     cb("📩 Периодичность", "settings:freq")])
        rows.append([cb("🗑 Удалить профиль", "pe:c:delete")])
    if has_rec:
        rows.append([cb("✏️ Имя", "pe:r:name"), cb("🏢 Компания", "pe:r:company")])
        rows.append([cb("📝 О себе", "pe:r:about"), cb("✉️ Контакт", "pe:r:contact")])
        rows.append([cb("🗑 Удалить профиль рекрутера", "pe:r:delete")])
    rows.append([cb("⬅️ В меню", "menu:main")])
    return _kb(rows)


def confirm_delete_kb(kind: str) -> InlineKeyboardMarkup:
    """Подтверждение удаления профиля: kind = 'c' | 'r'."""
    return _kb([
        [cb("🗑 Да, удалить", f"pe:{kind}:delete_ok")],
        [cb("✖️ Отмена", "pe:cancel")],
    ])


# ---------------------------------------------------------------- меню


def main_menu_kb(has_cand: bool, has_rec: bool, is_admin: bool = False) -> InlineKeyboardMarkup:
    """Inline-кнопки разделов под текстом главного меню (v2.2 T10).

    F1 убрал inline-меню в пользу постоянной reply-панели, но новичку
    без кнопок приходилось вводить команды вручную — теперь под текстом
    меню снова кнопки всех разделов, а панель снизу остаётся для
    быстрых действий. Меню по реально существующим профилям (P0-3):
    кандидат / рекрутер / оба.
    """
    rows = []
    if has_cand:
        rows.append([cb("🔎 Вакансии за неделю", "vac:0")])
        # v1.7 T8/T9: явный поиск вакансий и «Понравившиеся» — одним рядом
        rows.append([cb("🔍 Поиск вакансий", "find:start"),
                     cb("❤️ Понравившиеся", "lkd:0")])
    if has_rec:
        rows.append([cb("📋 Разместить вакансию", "post:start"),
                     cb("🔍 Поиск кандидатов", "search:start")])
        rows.append([cb("⭐ Избранное", "fav:0"), cb("📂 Мои вакансии", "myvac:open")])
    rows.append([cb("👤 Профиль", "profile:view"), cb("⚙️ Настройки", "settings:open")])
    rows.append([cb("🔄 Сменить роль", "role:switch")])
    if is_admin:
        rows.append([cb("🛡 Админ-панель", "adm:panel")])
    return _kb(rows)


def menu_reply_kb(has_rec: bool) -> ReplyKeyboardMarkup:
    """Постоянная reply-клавиатура (F1.1): быстрые действия всегда под рукой.

    v2.2 T10: сетка 2×2 — ряд из четырёх кнопок переносился на телефонах
    и выглядел рыхло; порядок текстов сохранён (хендлеры ловят F.text).
    Рекрутерам добавляется ряд «Разместить/Кандидаты». Хендлеры этих
    текстов регистрируются только с StateFilter(None) — визарды не
    перехватываются.
    """
    rows = [
        [KeyboardButton(text="🔎 Вакансии"), KeyboardButton(text="👤 Профиль")],
        [KeyboardButton(text="⚙️ Настройки"), KeyboardButton(text="☰ Меню")],
    ]
    if has_rec:
        rows.append([
            KeyboardButton(text="📋 Разместить"),
            KeyboardButton(text="🔍 Кандидаты"),
        ])
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)


def settings_kb(has_cand: bool, has_rec: bool, cand_active: bool = True,
                want_all: bool = False, rec_active: bool = True,
                is_admin: bool = False,
                cand_searchable: bool = True,
                cand_formats: list[str] | None = None,
                only_with_salary: bool = False,
                cand_geo_mode: str = "any") -> InlineKeyboardMarkup:
    """Настройки по реальным профилям (A5): деактивация кандидата и
    рекрутера — отдельными кнопками; «Роли/Периодичность/Все вакансии» —
    только при профиле кандидата. v1.2: видимость рекрутерам (searchable)
    — отдельный тоггл, не зависящий от активации. v1.4: фильтры подбора —
    формат работы (мультивыбор) и «только с зарплатой». v2.2 T7:
    гео-фильтр подбора — «любая страна» / «моя страна + удалёнка».
    v2.2 T10: парные ряды — экран вдвое короче. Смена роли, подписки и
    админ-панель — тоже здесь."""
    rows = []
    if has_cand:
        # v2.2 T10: парные ряды — экран вдвое короче, переключатели
        # состояния читаются по подписям кнопок
        rows.append([cb("🎭 Роли и уровень", "settings:roles"),
                     cb("📩 Периодичность", "settings:freq")])
        rows.append([cb("🌐 Все вакансии: ВКЛ" if want_all
                        else "🌐 Все вакансии: ВЫКЛ", "wantall:toggle"),
                     cb("💵 Только с зарплатой: ВКЛ" if only_with_salary
                        else "💵 Только с зарплатой: ВЫКЛ", "salary:toggle")])
        # v1.4: формат работы — выбранные через « · », пусто — «любой»
        fmts = " · ".join(FORMAT_TITLES[s] for s in (cand_formats or [])
                          if s in FORMAT_TITLES) or "любой"
        # v2.2 T7: гео-фильтр подбора
        rows.append([cb(f"🏠 Формат: {fmts}", "settings:fmt"),
                     cb("📍 Гео: моя страна + удалёнка"
                        if cand_geo_mode == "country_remote"
                        else "📍 Гео: любая страна", "geo:toggle")])
        rows.append([cb("🙈 Скрыть от рекрутеров" if cand_searchable
                        else "👁 Показать рекрутерам", "vis:toggle")])
        rows.append([cb("😴 Деактивировать профиль кандидата" if cand_active
                        else "🟢 Активировать профиль кандидата", "deact:cand")])
    if has_rec:
        rows.append([cb("😴 Деактивировать профиль рекрутера" if rec_active
                        else "🟢 Активировать профиль рекрутера", "deact:rec")])
    # v2.2 T8: подписки на поисковые запросы — всем (и кандидатам без профиля)
    rows.append([cb("🔔 Мои подписки", "ss:list"),
                 cb("🔄 Сменить роль", "role:switch")])
    if is_admin:
        rows.append([cb("🛡 Админ-панель", "adm:panel")])
    rows.append([cb("⬅️ В меню", "menu:main")])
    return _kb(rows)


def cand_formats_kb(selected: set[str]) -> InlineKeyboardMarkup:
    """v1.4: мультивыбор формата работы (экран из настроек). Слаги
    cf:remote|hybrid|onsite, «Готово» — cfdone, «Любой формат» — cf:any."""
    rows = [[cb(("✓ " if slug in selected else "") + title, f"cf:{slug}")]
             for slug, title in FORMAT_TITLES.items()]
    rows.append([cb("🌀 Любой формат", "cf:any")])
    rows.append([cb("✔️ Готово", "cfdone")])
    return _kb(rows)


# ---------------------------------------------------------------- поиск / пагинация


def search_filters_kb() -> InlineKeyboardMarkup:
    """Фильтры поиска кандидатов (D1/D2): роль, уровень, страна, фото;
    сброс и запуск поиска по фильтрам без слов."""
    return _kb([
        [cb("🎭 Фильтр по роли", "sf:role")],
        [cb("🎓 Фильтр по уровню", "sf:level")],
        [cb("🌍 Страна", "sf:country")],
        [cb("📸 Только с фото", "sf:photo")],
        [cb("🔍 Показать по фильтрам", "sf:go")],
        [cb("⬅️ Без фильтров", "sf:reset")],
    ])


def pager_kb(prefix: str, offset: int, page_size: int, total: int,
             *, next_offset: int | None = None,
             suffix: str = "") -> InlineKeyboardMarkup:
    """Пагинация: prefix — 'vac'/'spg'/'fav' и т.п., offset — текущий сдвиг.

    next_offset — куда ведёт «Ещё ›»: по умолчанию offset+page_size, но если
    страница оказалась короче (B9: дневной лимит обрезал выдачу поиска),
    следующий сдвиг = ровно на показанное, а не на целую страницу.

    v1.7 T5: suffix дописывается к callback_data ПОСЛЕ числа
    (f"{prefix}:{n}{suffix}") — так лента и поиск передают anchor среза
    (vac:<offset>:<anchor>): одобренная между страницами вакансия не даёт
    дублей. Итоговая длина callback_data должна оставаться ≤ 64 байт."""
    rows = []
    left = cb("‹ Назад", f"{prefix}:{max(0, offset - page_size)}{suffix}") \
        if offset > 0 else None
    if next_offset is None:
        next_offset = offset + page_size
    right = cb("Ещё ›", f"{prefix}:{next_offset}{suffix}") \
        if next_offset < total else None
    if left or right:
        row = [b for b in (left, right) if b]
        rows.append(row)
    return _kb(rows)


def digest_more_kb(mode: str, remaining: int) -> InlineKeyboardMarkup:
    """Кнопка «Показать ещё N» в дайджесте (P0-5): остаток не теряется.

    offset не нужен: страница помечается отправленной и выпадает из SQL
    (NOT EXISTS), поэтому кнопка всегда ведёт на первую страницу остатка.
    """
    return _kb([[cb(f"📩 Показать ещё {max(0, remaining)}", f"dgst:{mode}")]])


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

MOD_REJECT_REASONS = {
    "nocontact": "Нет контакта",
    "spam": "Спам / реклама",
    "dup": "Дубликат",
    "notvac": "Не вакансия",
    "none": "Без причины",
}


def moderation_kb(vacancy_id: int) -> InlineKeyboardMarkup:
    """Три кнопки карточки модерации (C3.3): одобрить, отклонить (с выбором
    причины), роли."""
    return _kb([
        [cb("✅ Одобрить", f"mod:{vacancy_id}:ok"),
         cb("❌ Отклонить", f"mod:{vacancy_id}:no")],
        [cb("🎭 Роли", f"mro:{vacancy_id}")],
    ])


def recmod_kb(user_id: int) -> InlineKeyboardMarkup:
    """v1.2: карточка нового рекрутера в предложке — активировать или
    отклонить доступ к анкетам кандидатов."""
    return _kb([
        [cb("✅ Активировать", f"recmod:{user_id}:ok"),
         cb("❌ Отклонить", f"recmod:{user_id}:no")],
    ])


def mod_reject_reasons_kb(vacancy_id: int) -> InlineKeyboardMarkup:
    """Причины отклонения (C3.1): выбор вместо мгновенного reject."""
    rows = [[cb(text, f"modr:{vacancy_id}:{code}")]
            for code, text in MOD_REJECT_REASONS.items()]
    return _kb(rows)


def moderation_roles_kb(vacancy_id: int, page: int,
                        selected: set[str]) -> InlineKeyboardMarkup:
    """Мультивыбор ролей вакансии в предложке (C3.2): как roles_kb,
    но колбэки mr:<vid>:<slug>:<page>, навигация mrp:<vid>:<page>,
    «Готово» → mrd:<vid>."""
    total_pages = (len(ROLES) + ROLES_PER_PAGE - 1) // ROLES_PER_PAGE
    page = max(0, min(page, total_pages - 1))
    chunk = ROLES[page * ROLES_PER_PAGE:(page + 1) * ROLES_PER_PAGE]
    rows = [
        [cb(("✓ " if r.slug in selected else "") + r.title,
            f"mr:{vacancy_id}:{r.slug}:{page}")]
        for r in chunk
    ]
    nav = []
    if page > 0:
        nav.append(cb("‹", f"mrp:{vacancy_id}:{page - 1}"))
    nav.append(cb(f"· {page + 1}/{total_pages} ·", f"mrp:{vacancy_id}:{page}"))
    if page < total_pages - 1:
        nav.append(cb("›", f"mrp:{vacancy_id}:{page + 1}"))
    rows.append(nav)
    rows.append([cb("✔️ Готово", f"mrd:{vacancy_id}")])
    return _kb(rows)


# ---------------------------------------------------------------- публикация вакансии: режим и превью (C1)


def vac_mode_kb() -> InlineKeyboardMarkup:
    """C1: способ публикации вакансии — текст целиком или по шагам."""
    return _kb([
        [cb("📝 Вставить текст целиком", "vmode:text")],
        [cb("🧩 По шагам", "vmode:steps")],
    ])


def vac_preview_kb() -> InlineKeyboardMarkup:
    """C1: превью вакансии из целого текста."""
    return _kb([
        [cb("✅ Отправить на модерацию", "vp:go")],
        [cb("✏️ Поправить заголовок", "vp:title"), cb("❌ Отмена", "vp:cancel")],
    ])
