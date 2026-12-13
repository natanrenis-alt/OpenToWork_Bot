"""Слой доступа к данным: все запросы в одном модуле (async SQLAlchemy).

Функции принимают AsyncSession — транзакциями управляют вызывающие.
Фильтры по JSON-полям (roles/levels) делаем в Python: объёмы в тысячи
записей это позволяет, а переносимость SQLite/PostgreSQL сохраняем.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from .models import (
    Broadcast, CandidateProfile, Channel, FsmRecord, KV, ResumeLike, ResumeReport,
    RecruiterProfile, SavedSearch, SeenExternalId, SentVacancy, User, Vacancy,
    VacancyApplication, VacancyLike, VacancyReport, utcnow,
)
from .parsing import (
    ParsedVacancy, contact_dedup_key, content_fingerprint, dedup_token_set,
    token_set_contains,
)
from .roles import match_candidate, tag_vacancy_roles


# ---------------------------------------------------------------- дедуп ключей


def compute_dedup_keys(title: str, company: str, description: str,
                       contact_value: str) -> tuple[str, str]:
    """(fingerprint, dedup_key) вакансии — единая точка вычисления.

    Используется и при вставке новых вакансий, и при бэкфилле старых строк
    (init_db): пока формула одна — ключи совпадают.
    """
    return (
        content_fingerprint(title, company, description),
        contact_dedup_key(title, company, contact_value),
    )


# ---------------------------------------------------------------- пользователи


async def upsert_user(s, user_id: int, username: str = "", first_name: str = "",
                      is_admin: bool = False) -> User:
    u = await s.get(User, user_id)
    if u is None:
        u = User(id=user_id, username=username or "", first_name=first_name or "",
                 is_admin=is_admin)
        s.add(u)
    else:
        new_username = (username or "").strip()
        if new_username and new_username != u.username:
            # username сменился: у кандидатов обновляем автогенерированный
            # контакт (пустой или @…), ручные http-ссылки не трогаем (B4)
            await s.execute(
                update(CandidateProfile)
                .where(CandidateProfile.user_id == user_id,
                       or_(CandidateProfile.contact == "",
                           CandidateProfile.contact.like("@%")))
                .values(contact=f"@{new_username}"))
        if username:
            u.username = username
        if first_name:
            u.first_name = first_name
        if is_admin:
            u.is_admin = True
        # раз апдейт пришёл — бот снова может писать пользователю (P0-4):
        # раньше «разблокировал → /start» оставался навсегда без ответа
        u.blocked = False
        u.last_seen = utcnow()
    await s.flush()
    return u


def candidate_contact_url(c: CandidateProfile, user: User | None) -> str:
    """Актуальная ссылка на кандидата для кнопки «Написать» (B4).

    Приоритет: ручной http-контакт профиля как есть → текущий username из
    Telegram → глубинная ссылка tg://user?id=… (без username Telegram
    может ограничивать написание, но связь возможна).
    """
    if (c.contact or "").startswith("http"):
        return c.contact
    if user is not None and user.username:
        return f"https://t.me/{user.username}"
    return f"tg://user?id={c.user_id}"


async def get_user(s, user_id: int) -> User | None:
    return await s.get(User, user_id)


async def set_verified(s, user_id: int) -> None:
    u = await s.get(User, user_id)
    if u and not u.verified_at:
        u.verified_at = utcnow()
        await s.flush()


def verify_lock_left(user: User | None) -> int:
    """Секунды до конца блокировки верификации (0 — блокировки нет)."""
    if user is None or user.verify_locked_until is None:
        return 0
    return max(0, int((user.verify_locked_until - utcnow()).total_seconds()))


async def set_verify_lock(s, user_id: int, cooldown_sec: int) -> None:
    """Заблокировать выдачу новых примеров на cooldown_sec секунд."""
    u = await s.get(User, user_id)
    if u is not None:
        u.verify_locked_until = utcnow() + timedelta(seconds=cooldown_sec)
        await s.flush()


async def mark_blocked(s, user_id: int, blocked: bool = True) -> None:
    u = await s.get(User, user_id)
    if u:
        u.blocked = blocked
        await s.flush()


async def set_banned(s, user_id: int, banned: bool = True) -> int | None:
    """Настоящий бан админом (P0-4). None — пользователя нет в БД.

    B8: при бане закрываются все pending/approved вакансии пользователя и
    деактивируются его профили (кандидат/рекрутер). При разбане ничего не
    восстанавливается — профили включаются вручную. Возвращает число
    закрытых вакансий (при разбане — 0)."""
    u = await s.get(User, user_id)
    if u is None:
        return None
    u.banned = banned
    closed = 0
    if banned:
        res = await s.execute(
            update(Vacancy)
            .where(Vacancy.author_user_id == user_id,
                   Vacancy.status.in_(("pending", "approved")))
            .values(status="closed"))
        closed = int(res.rowcount or 0)
        await s.execute(update(CandidateProfile)
                        .where(CandidateProfile.user_id == user_id)
                        .values(active=False))
        await s.execute(update(RecruiterProfile)
                        .where(RecruiterProfile.user_id == user_id)
                        .values(active=False))
    await s.flush()
    return closed


async def all_user_ids(s, *, only_active_profiles: bool = False,
                       exclude_blocked: bool = True) -> list[int]:
    q = select(User.id)
    if exclude_blocked:
        q = q.where(User.blocked.is_(False), User.banned.is_(False))
    if only_active_profiles:
        q = q.join(CandidateProfile, CandidateProfile.user_id == User.id).where(
            CandidateProfile.active.is_(True))
    rows = await s.scalars(q)
    return list(rows)


# ---------------------------------------------------------------- кандидаты


async def set_candidate(s, user_id: int, **fields) -> CandidateProfile:
    """Создать/обновить профиль кандидата.

    v2.2 T5: пустые значения (""/None) не затирают существующие данные —
    дополнение анкеты передаёт только заполненные поля, а пропуск шага
    не должен стирать то, что кандидат уже загрузил (CV, фото). Прежнее
    поведение было безопасно: визард выполнялся только на новом профиле.

    Проверка полей — по КЛАССУ модели: hasattr на экземпляре, вытянутом
    из БД, лениво грузит deferred-колонки (cv_blob/photo_blob) — в
    async-SQLAlchemy это MissingGreenlet. Класс атрибутов не грузит.
    """
    c = await s.get(CandidateProfile, user_id)
    if c is None:
        c = CandidateProfile(user_id=user_id)
        s.add(c)
    for k, v in fields.items():
        if v in ("", None):
            continue
        if hasattr(CandidateProfile, k):
            setattr(c, k, v)
    await s.flush()
    return c


async def get_candidate(s, user_id: int) -> CandidateProfile | None:
    return await s.get(CandidateProfile, user_id)


async def toggle_candidate_active(s, user_id: int) -> bool | None:
    """Вкл/выкл участие в подборе (лента instant/дайджестов).

    v1.2: видимость рекрутерам — отдельный флаг searchable
    (toggle_candidate_searchable); deactivate больше не прячет анкету."""
    c = await s.get(CandidateProfile, user_id)
    if c is None:
        return None
    c.active = not c.active
    await s.flush()
    return c.active


async def toggle_candidate_searchable(s, user_id: int) -> bool | None:
    """Вкл/выкл видимость анкеты рекрутерам (v1.2): поиск, избранное,
    лайки/CV/видео. Лента вакансий (active) не трогается — кандидат
    может спрятаться от рекрутеров, не теряя подбор."""
    c = await s.get(CandidateProfile, user_id)
    if c is None:
        return None
    c.searchable = not c.searchable
    await s.flush()
    return c.searchable


async def delete_candidate(s, user_id: int) -> bool:
    """Удалить профиль кандидата (B1.6): сам профиль, лайки на него и
    закрытие его открытых репортов. Вакансии не трогаем (их нет у
    кандидата), User остаётся. False — профиля не было.

    v1.9 T3: приватность — вместе с профилем уходят и все его следы:
    отклики на вакансии, репорты на карточку (раньше только помечались
    resolved) и KV-флаги платных поднятий/уведомлений о лайках
    (paid:<kind>:<rid>:<cid>, rlike_notified:<rid>:<cid>)."""
    c = await s.get(CandidateProfile, user_id)
    if c is None:
        return False
    await s.delete(c)
    await s.execute(delete(ResumeLike).where(ResumeLike.candidate_id == user_id))
    await s.execute(delete(VacancyApplication).where(
        VacancyApplication.user_id == user_id))
    await s.execute(delete(ResumeReport).where(
        ResumeReport.candidate_id == user_id))
    await s.execute(delete(KV).where(
        KV.key.like(f"paid:%:%:{user_id}")))
    await s.execute(delete(KV).where(
        KV.key.like(f"rlike_notified:%:{user_id}")))
    await s.flush()
    return True


def candidate_matches(c: CandidateProfile | InstantCandidate,
                      v: Vacancy) -> bool:
    """Матчинг кандидат ↔ вакансия (v1.4: + формат работы и зарплата;
    v2.2 T7: + гео-фильтр).

    Доступ по атрибутам: подходит и целый профиль, и лёгкий
    InstantCandidate — в нём есть все поля матчинга, включая фильтры
    work_formats/only_with_salary/geo_mode/country_code (выборка из
    8 колонок). getattr — на случай тестовых заглушек без новых полей."""
    return match_candidate(c.roles or [], c.levels or [], bool(c.want_all),
                           v.roles or [], v.grade or "",
                           cand_formats=c.work_formats or [],
                           only_with_salary=bool(c.only_with_salary),
                           vac_format=v.work_format or "",
                           vac_salary=v.salary or "",
                           geo_mode=getattr(c, "geo_mode", "") or "any",
                           cand_country=getattr(c, "country_code", "") or "",
                           vac_location=v.location or "")


def _search_ids_stmt(words: list[str], *, only_photo: bool = False,
                     country: str = ""):
    """Первый шаг поиска кандидатов (E): лёгкий SELECT без тяжёлых полей.

    Тянем только user_id/roles/levels — раньше ORM-объекты всех активных
    анкет (с about до 4000 символов) загружались целиком, чтобы отфильтровать
    роль/уровень/страну в Python. Страна — теперь SQL-фильтр (LIKE с
    экранированием, как у слов поиска), условие «есть title или about» —
    тоже в SQL.
    """
    q = (
        select(CandidateProfile.user_id, CandidateProfile.roles,
               CandidateProfile.levels)
        .join(User, User.id == CandidateProfile.user_id)
        .where(CandidateProfile.active.is_(True),
               # v1.2: скрытые от рекрутеров анкеты в выдаче не участвуют
               CandidateProfile.searchable.is_(True),
               User.blocked.is_(False), User.banned.is_(False),
               or_(CandidateProfile.title != "", CandidateProfile.about != ""))
        .order_by(CandidateProfile.updated_at.desc())
    )
    if words:
        for w in words:
            # B9: % и _ — служебные символы LIKE, экранируем их
            esc = w.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{esc}%"
            q = q.where(func.lower(CandidateProfile.title).like(like, escape="\\")
                        | func.lower(CandidateProfile.about).like(like, escape="\\")
                        | func.lower(func.coalesce(CandidateProfile.links, "")).like(
                            like, escape="\\"))
    if only_photo:
        # фильтр в SQL: не тянем deferred-блобы ради проверки
        q = q.where(or_(CandidateProfile.photo_file_id != "",
                        CandidateProfile.photo_blob.is_not(None)))
    country_l = (country or "").strip()
    if country_l:
        # E: страна — SQL-фильтр. lower()/LIKE в SQLite не понимают
        # кириллицу (только ASCII), в PostgreSQL — понимают: поэтому
        # точное вхождение ИЛИ регистронезависимое — на каждом диалекте
        # срабатывает своя ветка. % и _ экранируются, как у слов поиска.
        esc_raw = (country_l.replace("\\", "\\\\").replace("%", "\\%")
                   .replace("_", "\\_"))
        esc_low = esc_raw.lower()
        q = q.where(
            CandidateProfile.country.like(f"%{esc_raw}%", escape="\\")
            | func.lower(CandidateProfile.country).like(
                f"%{esc_low}%", escape="\\"))
    return q


async def search_candidates(s, words: list[str], *, role: str = "",
                            level: str = "", country: str = "",
                            only_photo: bool = False, limit: int = 200,
                            ) -> list[CandidateProfile]:
    """Поиск кандидатов: слова (title/about/company), роль, уровень, страна, фото.

    Профили неактивные и без about не показываем. Сортировка — по
    updated_at DESC (D4): кто недавно обновлялся, тот выше. limit
    применяется ПОСЛЕ фильтров.

    E (v1.4): двухшаговая схема — сначала лёгкий SELECT только
    user_id/roles/levels (страна и «не пустая анкета» — уже в SQL), роль и
    уровень проверяем в Python по этим колонкам; потом догружаем полные
    анкеты найденных id кусками по 500. Тексты всех анкет (about до 4000
    символов) больше не ездят в память на каждый поиск.

    B9: % и _ из запроса пользователя экранируются (поиск «100%» больше
    не матчит всех подряд), лимит выдачи — SEARCH_MAX_RESULTS.
    """
    rows = (await s.execute(
        _search_ids_stmt(words, only_photo=only_photo, country=country))).all()
    ids: list[int] = []
    for user_id, roles, levels in rows:
        if role and role not in (roles or []):
            continue
        if level and level not in (levels or []):
            continue
        ids.append(user_id)
        if len(ids) >= limit:
            break
    by_id: dict[int, CandidateProfile] = {}
    for chunk in _chunks(ids, 500):
        for c in await s.scalars(
                select(CandidateProfile).where(CandidateProfile.user_id.in_(chunk))):
            by_id[c.user_id] = c
    return [by_id[i] for i in ids if i in by_id]


async def visible_candidates(s, ids: list[int]) -> list[CandidateProfile]:
    """Кандидаты из списка id, которых ещё можно показывать рекрутеру.

    v1.2: страницы выдачи берут анкеты по id из FSM — между запросом и
    следующей страницей кандидат мог скрыться (searchable=0), выключить
    анкету или заблокировать бота. Перед показом перепроверяем тот же
    предикат, что и в поиске (active + searchable + не blocked/banned);
    порядок исходной выдачи сохраняется.
    """
    if not ids:
        return []
    rows = list(await s.scalars(
        select(CandidateProfile)
        .join(User, User.id == CandidateProfile.user_id)
        .where(CandidateProfile.user_id.in_(ids),
               CandidateProfile.active.is_(True),
               CandidateProfile.searchable.is_(True),
               User.blocked.is_(False), User.banned.is_(False))))
    by_id = {c.user_id: c for c in rows}
    return [by_id[i] for i in ids if i in by_id]


# ---------------------------------------------------------------- антискрейп поиска (D5)


def _msk_date() -> str:
    """Текущая дата по Москве — ключ дневного счётчика просмотров анкет."""
    from zoneinfo import ZoneInfo

    from datetime import datetime

    return datetime.now(ZoneInfo("Europe/Moscow")).strftime("%Y-%m-%d")


def search_counter_key(user_id: int) -> str:
    return f"search:{user_id}:{_msk_date()}"


async def search_shown_today(s, user_id: int) -> int:
    """Сколько карточек кандидатов рекрутер уже посмотрел сегодня (МСК)."""
    val = await kv_get(s, search_counter_key(user_id))
    return int(val) if val and val.isdigit() else 0


async def bump_search_counter(s, user_id: int, shown: int) -> None:
    """Начислить очки дневного бюджета (D5; v1.2: карточка = 1 очко,
    CV/video — весом SEARCH_CV_COST/SEARCH_VIDEO_COST)."""
    total = await search_shown_today(s, user_id) + shown
    await kv_set(s, search_counter_key(user_id), str(total))


def media_paid_key(kind: str, recruiter_id: int, candidate_id: int) -> str:
    """Ключ «за этот файл уже платил сегодня»: значение — дата МСК.

    kind: 'cv' | 'vid'. Повторная выгрузка того же файла тому же
    рекрутеру в тот же день бесплатна — данные у него уже есть, а
    бесконечные повторы не должны выжигать бюджет."""
    return f"paid:{kind}:{recruiter_id}:{candidate_id}"


async def media_paid_today(s, kind: str, recruiter_id: int,
                           candidate_id: int) -> bool:
    val = await kv_get(s, media_paid_key(kind, recruiter_id, candidate_id))
    return val == _msk_date()


async def mark_media_paid(s, kind: str, recruiter_id: int,
                          candidate_id: int) -> None:
    await kv_set(s, media_paid_key(kind, recruiter_id, candidate_id),
                 _msk_date())


@dataclass(slots=True)
class InstantCandidate:
    """Лёгкая строка кандидата для instant-матчинга (v1.4).

    Только поля, которые нужны candidate_matches и доставке
    (user_id/roles/levels/want_all + фильтры work_formats/
    only_with_salary + гео geo_mode/country_code из v2.2 T7); создан,
    чтобы candidates_for_instant не тянул целые профили
    (about/медиа/прочее). Работает с candidate_matches так же, как
    CandidateProfile — доступ по атрибутам.
    """

    user_id: int
    roles: list
    levels: list
    want_all: bool
    work_formats: list
    only_with_salary: bool
    geo_mode: str = "any"
    country_code: str = ""


async def candidates_for_instant(s) -> list[InstantCandidate]:
    """Активные кандидаты с мгновенной доставкой — ЛЁГКАЯ выборка.

    v1.4: раньше тянулись целые ORM-строки профилей (about до 4000
    символов, title, links, контакт, дата рождения анкеты…), хотя матчит
    только 6 колонок — а запрос ходит каждый INSTANT_TICK_SEC. Теперь
    выбираются ровно они без ORM-гидрации целиком; фильтры
    active/blocked/banned/frequency остаются в SQL, а тяжёлые поля
    подгружаются только там, где нужны (карточка кандидата), как и раньше.
    v2.2 T7: + geo_mode/country_code для гео-фильтра подбора."""
    q = (
        select(CandidateProfile.user_id, CandidateProfile.roles,
               CandidateProfile.levels, CandidateProfile.want_all,
               CandidateProfile.work_formats,
               CandidateProfile.only_with_salary,
               CandidateProfile.geo_mode, CandidateProfile.country_code)
        .join(User, User.id == CandidateProfile.user_id)
        .where(CandidateProfile.active.is_(True), User.blocked.is_(False),
               User.banned.is_(False),
               CandidateProfile.frequency == "instant")
    )
    return [InstantCandidate(*row) for row in (await s.execute(q)).all()]


async def digest_due_candidates(s, mode: str) -> list[CandidateProfile]:
    """Кому пора слать дайджест (mode: daily|weekly): активные + окно периода."""
    now = utcnow()
    period = timedelta(hours=20) if mode == "daily" else timedelta(days=6)
    q = (
        select(CandidateProfile)
        .join(User, User.id == CandidateProfile.user_id)
        .where(CandidateProfile.active.is_(True), User.blocked.is_(False),
               User.banned.is_(False),
               CandidateProfile.frequency == mode)
    )
    out = []
    for c in await s.scalars(q):
        if c.last_digest_at is None or (now - c.last_digest_at) >= period:
            out.append(c)
    return out


async def digest_due_user_ids(s, mode: str) -> list[int]:
    """v1.7 T4: лёгкий вариант digest_due_candidates — только user_id.

    run_digests использует от результата ровно одно поле (user_id), а
    старая выборка грузила целые ORM-профили (about до 4000 символов)
    всех подписчиков режима. Здесь те же условия (active, не blocked/
    banned, frequency == mode), но окно last_digest_at фильтруется в SQL,
    а не в Python. Старую функцию оставляем — её используют тесты.
    """
    period = timedelta(hours=20) if mode == "daily" else timedelta(days=6)
    q = (
        select(CandidateProfile.user_id)
        .join(User, User.id == CandidateProfile.user_id)
        .where(CandidateProfile.active.is_(True), User.blocked.is_(False),
               User.banned.is_(False),
               CandidateProfile.frequency == mode,
               or_(CandidateProfile.last_digest_at.is_(None),
                   CandidateProfile.last_digest_at <= utcnow() - period))
    )
    return list(await s.scalars(q))


# ---------------------------------------------------------------- рекрутеры


async def set_recruiter(s, user_id: int, **fields) -> RecruiterProfile:
    r = await s.get(RecruiterProfile, user_id)
    if r is None:
        r = RecruiterProfile(user_id=user_id)
        s.add(r)
    for k, v in fields.items():
        if hasattr(r, k):
            setattr(r, k, v)
    await s.flush()
    return r


async def get_recruiter(s, user_id: int) -> RecruiterProfile | None:
    return await s.get(RecruiterProfile, user_id)


async def set_recruiter_active(s, user_id: int,
                               active: bool) -> RecruiterProfile | None:
    """Модерация рекрутеров (v1.2): активация/отключение решения админа.
    None — профиля нет."""
    r = await s.get(RecruiterProfile, user_id)
    if r is None:
        return None
    r.active = active
    await s.flush()
    return r


async def toggle_recruiter_active(s, user_id: int) -> bool | None:
    r = await s.get(RecruiterProfile, user_id)
    if r is None:
        return None
    r.active = not r.active
    await s.flush()
    return r.active


async def delete_recruiter(s, user_id: int) -> bool:
    """Удалить профиль рекрутера (B1.6): профиль и его лайки анкет.
    Вакансии рекрутера НЕ удаляются (могут быть уже опубликованы).
    False — профиля не было."""
    r = await s.get(RecruiterProfile, user_id)
    if r is None:
        return False
    await s.delete(r)
    await s.execute(delete(ResumeLike).where(ResumeLike.recruiter_id == user_id))
    await s.flush()
    return True


# ---------------------------------------------------------------- вакансии


# v1.4: нечёткий дедуп репостов — минимальный размер множества токенов:
# короткие тексты (< 20 токенов) сравниваются только точным fingerprint
# (на мелких множествах коэффициент прыгает), реальный репост всегда
# длиннее.
# v1.5: порог «пересечение ≥ 0.8» заменён правилом вложенности множеств
# (token_set_contains): шаблон одной компании с другой должностью больше
# не глушится как «репост» — см. докстринг _loose_duplicate_exists.
_LOOSE_MIN_TOKENS = 20


async def _loose_duplicate_exists(s, pv: ParsedVacancy, dedup_contact: str,
                                   ttl_border: datetime,
                                   author_user_id: int | None) -> bool:
    """v1.4: нечёткий дедуп — репост с добавленной шапкой/хэштегами.

    Точный fingerprint (первые 400 символов нормализованного текста) такой
    репост не ловит: шапка сдвигает весь текст, хэштеги меняют хвост.
    Сравниваем множества нормализованных токенов с недавними вакансиями
    ТОГО ЖЕ контакта или компании (узкий префильтр, полнотекстовый поиск
    не нужен).

    v1.5: репост узнаётся по ВЛОЖЕННОСТИ множеств — исходный текст целиком
    лежит в репосте, шапка/хэштеги только добавляют токены. Порог
    «пересечение ≥ 0.8 по меньшему» резал РАЗНЫЕ вакансии одной компании:
    шаблонное описание с другой должностью даёт ~95% общих токенов при
    1–2 заменённых словах — и вторая вакансия молча терялась. Заменённый
    токен теперь разрушает вложимость; цена — репост с правкой слова
    изредка доезжает до модерации видимым дублем.
    Исключение B5 действует и здесь: свои rejected/closed той же
    вакансии дублем не считаются — исправленную версию можно отправить.
    """
    new_tokens = dedup_token_set(pv.title, pv.company, pv.description)
    if len(new_tokens) < _LOOSE_MIN_TOKENS:
        return False
    conds = []
    if dedup_contact:
        conds.append(func.lower(Vacancy.contact_value)
                     == dedup_contact.strip().lstrip("@").lower())
    company = (pv.company or "").strip()
    if company:
        conds.append(func.lower(Vacancy.company) == company.lower())
    if not conds:
        return False  # без контакта и компании нечего сужать — только точный дедуп
    q = select(Vacancy.title, Vacancy.company, Vacancy.description).where(
        Vacancy.posted_at >= ttl_border, or_(*conds))
    if author_user_id is not None:
        q = q.where(~((Vacancy.author_user_id == author_user_id)
                      & Vacancy.status.in_(("rejected", "closed"))))
    for title, old_company, descr in (await s.execute(q)).all():
        old_tokens = dedup_token_set(title, old_company, descr)
        if len(old_tokens) < _LOOSE_MIN_TOKENS:
            continue
        # v1.5: вложенность множеств — репост есть исходный текст плюс
        # шапка/хэштеги; заменённое слово (другая должность) = не репост
        if token_set_contains(new_tokens, old_tokens):
            return True
    return False


async def insert_parsed_vacancy(s, pv: ParsedVacancy, *, ttl_days: int = 21,
                               auto_approve: bool = False,
                               author_user_id: int | None = None) -> Vacancy | None:
    """Новая вакансия из воркера/рекрутера. None — дубликат.

    Дубликат по external_id (живая вакансия или надгробие от TTL-удаления)
    ИЛИ по содержимому: та же вакансия из другого источника/репост в том же
    канале узнаются по fingerprint (title|company|description) или dedup_key
    (title|company|контакт) среди НЕ устаревших по TTL вакансий любого
    статуса — отклонённое админом в модерацию не возвращается. ИСКЛЮЧЕНИЕ
    (B5): собственные rejected/closed вакансии того же рекрутера дублем не
    считаются — исправленную версию можно отправить заново.

    auto_approve: источник доверенный и у вакансии есть роли — сразу
    approved (мимо предложки), доставкой займётся instant_delivery_tick.

    Гонку «проверили — вставили» между двумя воркерами ловит savepoint:
    IntegrityError по unique-индексу откатывает только вставку.
    """
    if await vacancy_exists(s, pv.external_id):
        return None
    primary = pv.primary_contact
    posted = pv.posted_at_iso or ""
    try:
        dt = datetime.fromisoformat(posted.replace("Z", "+00:00"))
    except ValueError:
        dt = None
    if dt is None:
        posted_dt = utcnow()
    elif dt.tzinfo:  # aware — переводим в UTC; naive считаем уже UTC
        posted_dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    else:
        posted_dt = dt
    # контакт для dedup_key — только личный (username/user_id)
    dedup_contact = (primary.value if primary and primary.is_personal else "")
    fingerprint, dedup_key = compute_dedup_keys(
        pv.title, pv.company, pv.description, dedup_contact)
    ttl_border = utcnow() - timedelta(days=ttl_days)
    dup_cond = Vacancy.fingerprint == fingerprint
    if dedup_key:
        dup_cond = dup_cond | (Vacancy.dedup_key == dedup_key)
    if author_user_id is not None:
        # свои отклонённые/закрытые — не дубликат (B5: повторная отправка
        # после отказа/закрытия разрешена тому же автору)
        dup_cond = dup_cond & ~(
            (Vacancy.author_user_id == author_user_id)
            & Vacancy.status.in_(("rejected", "closed")))
    if await s.scalar(select(Vacancy.id).where(
            Vacancy.posted_at >= ttl_border, dup_cond).limit(1)):
        return None  # уже видели это содержимое — и отклонённое не возвращаем
    if await _loose_duplicate_exists(s, pv, dedup_contact, ttl_border,
                                     author_user_id):
        return None  # v1.4: репост с шапкой/хэштегами — тот же текст, не новость
    v = Vacancy(
        source=pv.source or "unknown",
        external_id=pv.external_id,
        author_user_id=author_user_id,
        # отпечаток содержимого: одна и та же вакансия из разных источников
        fingerprint=fingerprint,
        dedup_key=dedup_key,
        title=(pv.title or "")[:250],
        company=(pv.company or "")[:80],
        salary=(pv.salary or "")[:120],
        work_format=pv.work_format[:60],
        employment=pv.employment[:60],
        grade=pv.grade or "",
        location=(pv.location or "")[:120],
        description=pv.description or "",
        skills=list(pv.skills or [])[:10],
        contact_kind=primary.kind if primary else "",
        contact_value=primary.value if primary else "",
        contact_display=(primary.display if primary else "")[:120],
        contact_url=(primary.url if primary else "")[:250],
        extra_contacts=[
            {"kind": c.kind, "value": c.value, "display": c.display, "url": c.url}
            for c in (pv.contacts or [])
            if c.is_personal and c is not primary
        ][:5],
        url=(pv.url or "")[:500],
        roles=tag_vacancy_roles(pv.title, pv.skills, pv.description),
        status="pending",
        posted_at=posted_dt,
    )
    if auto_approve and v.roles and pv.source != "recruiter":
        # доверенный источник: дедуп пройден, роли есть — сразу в общий пул.
        # Вакансии рекрутеров — всегда только в модерацию (C4.3)
        v.status = "approved"
        v.approved_at = utcnow()
        v.decided_by = 0
        v.pushed_at = utcnow()
    try:
        async with s.begin_nested():
            s.add(v)
            await s.flush()
    except IntegrityError:
        return None  # дубликат пролез мимо проверки (гонка) — не ошибка
    return v


async def find_live_duplicate(s, pv: ParsedVacancy, *,
                              ttl_days: int = 21) -> Vacancy | None:
    """Живой дубликат (pending/approved) того же содержимого — чтобы
    объяснить рекрутеру, ПОЧЕМУ вакансия не принята (B5): «уже опубликована
    или ждёт модерации», а не безликое «уже отправлена ранее»."""
    primary = pv.primary_contact
    dedup_contact = (primary.value if primary and primary.is_personal else "")
    fingerprint, dedup_key = compute_dedup_keys(
        pv.title, pv.company, pv.description, dedup_contact)
    ttl_border = utcnow() - timedelta(days=ttl_days)
    dup_cond = Vacancy.fingerprint == fingerprint
    if dedup_key:
        dup_cond = dup_cond | (Vacancy.dedup_key == dedup_key)
    return await s.scalar(select(Vacancy).where(
        Vacancy.posted_at >= ttl_border, dup_cond,
        Vacancy.status.in_(("pending", "approved"))).limit(1))


async def get_vacancy(s, vacancy_id: int) -> Vacancy | None:
    return await s.get(Vacancy, vacancy_id)


async def vacancy_exists(s, external_id: str) -> bool:
    """external_id уже видели: живая вакансия или надгробие от TTL-удаления."""
    if await s.scalar(select(Vacancy.id).where(Vacancy.external_id == external_id)):
        return True
    return await s.get(SeenExternalId, external_id) is not None


async def add_tombstone(s, external_id: str) -> None:
    """Надгробие: external_id уже обработан — источник не дёргаем повторно.

    Идемпотентно (сначала смотрим, нет ли записи уже). Зачем: hirify_pass
    зеркалит посты каналов — карточка-дубликат по fingerprint/dedup_key не
    создаёт строку в БД, `vacancy_exists` на следующем проходе снова ложна,
    и каждые 15 минут повторяются fetch_detail + fetch_contacts (T2). Тот же
    хелпер — для карточек без бесплатных контактов (B6). flush сразу, чтобы
    `vacancy_exists` внутри того же прохода видела надгробие."""
    if await s.get(SeenExternalId, external_id) is None:
        s.add(SeenExternalId(external_id=external_id))
        await s.flush()


async def pending_unpushed(s, limit: int = 10) -> list[Vacancy]:
    q = (
        select(Vacancy)
        .where(Vacancy.status == "pending", Vacancy.pushed_at.is_(None))
        .order_by(Vacancy.created_at)
        .limit(limit)
    )
    return list(await s.scalars(q))


async def count_recruiter_pending(s, user_id: int) -> int:
    """C2.1: сколько вакансий рекрутера ждут модерации (closed не в счёт)."""
    return int(await s.scalar(
        select(func.count()).select_from(Vacancy).where(
            Vacancy.author_user_id == user_id,
            Vacancy.status == "pending")) or 0)


async def count_recruiter_submitted(s, user_id: int, hours: int = 24) -> int:
    """C2.1: отправки рекрутера за последние hours часов (без closed)."""
    border = utcnow() - timedelta(hours=hours)
    return int(await s.scalar(
        select(func.count()).select_from(Vacancy).where(
            Vacancy.author_user_id == user_id,
            Vacancy.created_at >= border,
            Vacancy.status != "closed")) or 0)


async def recruiter_vacancies(s, user_id: int, *, limit: int = 10,
                              offset: int = 0) -> tuple[list[Vacancy], int]:
    """C2.2: «Мои вакансии» — страница + сколько всего (свежие первыми)."""
    total = int(await s.scalar(
        select(func.count()).select_from(Vacancy).where(
            Vacancy.author_user_id == user_id)) or 0)
    q = (select(Vacancy).where(Vacancy.author_user_id == user_id)
         .order_by(Vacancy.created_at.desc())
         .offset(offset).limit(limit))
    return list(await s.scalars(q)), total


async def close_recruiter_vacancy(s, user_id: int,
                                  vacancy_id: int) -> Vacancy | None:
    """C2.2: снять вакансию с публикации (только владелец; только из
    pending/approved). None — не найдена/чужая/уже закрыта."""
    v = await s.get(Vacancy, vacancy_id)
    if v is None or v.author_user_id != user_id:
        return None
    if v.status not in ("pending", "approved"):
        return None
    v.status = "closed"
    await s.flush()
    return v


async def extend_recruiter_vacancy(s, user_id: int, vacancy_id: int,
                                   ttl_days: int,
                                   max_extensions: int = 2) -> Vacancy | None:
    """C1: продлить свою approved-вакансию на ttl_days.

    posted_at = utcnow() (TTL отсчитывается заново), extensions += 1.
    approved_at и sent_vacancies НЕ трогаем — повторной рассылки нет, лента
    «за неделю» не дёргается. None — не владелец / не approved / лимит
    продлений исчерпан."""
    v = await s.get(Vacancy, vacancy_id)
    if v is None or v.author_user_id != user_id:
        return None
    if v.status != "approved":
        return None
    if (v.extensions or 0) >= max_extensions:
        return None
    v.extensions = (v.extensions or 0) + 1
    v.posted_at = utcnow()
    await s.flush()
    return v


async def expiring_recruiter_vacancies(s, ttl_days: int,
                                       warn_days: int) -> list[Vacancy]:
    """C1: approved-вакансии с автором, до TTL-удаления которых осталось
    ≤ warn_days дней (и которые ещё не истекли) — им пора предложить
    продление."""
    now = utcnow()
    q = select(Vacancy).where(
        Vacancy.status == "approved",
        Vacancy.author_user_id.is_not(None),
        # ещё жива: posted_at + ttl > now
        Vacancy.posted_at > now - timedelta(days=ttl_days),
        # до удаления ≤ warn_days: posted_at + ttl - now ≤ warn
        Vacancy.posted_at <= now + timedelta(days=warn_days - ttl_days),
    ).order_by(Vacancy.posted_at)
    return list(await s.scalars(q))


async def count_pending(s) -> int:
    """Всего вакансий в статусе pending (независимо от отправки в предложку)."""
    return int(await s.scalar(
        select(func.count())
        .select_from(Vacancy)
        .where(Vacancy.status == "pending")))


async def requeue_pending(s) -> int:
    """Вернуть pending-вакансии в очередь отправки (pushed_at=NULL).

    Возвращает число вакансий, реально снятых с «отправлено».
    """
    res = await s.execute(
        update(Vacancy)
        .where(Vacancy.status == "pending", Vacancy.pushed_at.is_not(None))
        .values(pushed_at=None))
    return int(res.rowcount or 0)


async def retag_empty_roles(s) -> tuple[int, int]:
    """v1.8 T4: перетегировать вакансии pending/approved без ролей.

    Для каждой вакансии со статусом pending/approved и пустыми roles
    пересчитывает tag_vacancy_roles(title, skills, description) и пишет
    результат. Возвращает (сколько получили роли, сколько всего было
    без ролей). approved_at не меняет и доставку не запускает — роли
    видны в карточке при следующем показе/рассылке.
    """
    rows = list(await s.scalars(
        select(Vacancy).where(Vacancy.status.in_(("pending", "approved")))))
    retagged = 0
    total = 0
    for v in rows:
        if v.roles:
            continue
        total += 1
        roles = tag_vacancy_roles(v.title, v.skills or [], v.description or "")
        if roles:
            v.roles = roles
            retagged += 1
    await s.flush()
    return retagged, total


async def mark_pushed(s, vacancy_ids: list[int]) -> None:
    if not vacancy_ids:
        return
    await s.execute(
        update(Vacancy).where(Vacancy.id.in_(vacancy_ids))
        .values(pushed_at=utcnow()))


async def close_channel_vacancy(s, external_id: str) -> bool:
    """F3: вакансия закрыта источником (пост канала отредактирован на
    «вакансия закрыта»). Закрываем только approved: pending ещё не
    публиковалась, rejected/closed уже не в выдаче. Все выборки доставки
    и ленты фильтруют status == "approved" — «closed» выпадает из них сам.
    True — закрыли ровно одну вакансию.
    """
    res = await s.execute(
        update(Vacancy)
        .where(Vacancy.external_id == external_id,
               Vacancy.status == "approved")
        .values(status="closed")
        .execution_options(synchronize_session=False))
    return res.rowcount == 1


async def decide_vacancy(s, vacancy_id: int, approved: bool, admin_id: int,
                         note: str = "") -> Vacancy | None:
    """Решение модератора по pending-вакансии.

    A2: условный UPDATE вместо «get → проверка → запись» — два админа,
    нажавшие кнопки одновременно, больше не перезапишут статус друг
    друга: UPDATE ловит только pending, второй вызов получает rowcount=0
    и возвращает None. None — вакансии нет или она уже не pending.
    """
    res = await s.execute(
        update(Vacancy)
        .where(Vacancy.id == vacancy_id, Vacancy.status == "pending")
        .values(status="approved" if approved else "rejected",
                approved_at=utcnow() if approved else None,
                decided_by=admin_id, rejection_note=note[:250])
        .execution_options(synchronize_session=False))
    if res.rowcount != 1:
        return None
    return await s.get(Vacancy, vacancy_id, populate_existing=True)


async def restore_vacancy(s, vacancy_id: int) -> Vacancy | None:
    """B7: вернуть автоскрытую вакансию в публикацию (hidden → approved).

    approved_at НЕ меняем — повторной рассылки не будет (окно «свежих»
    считается от него). Открытые репорты закрываются, чтобы порог
    автоскрытия не сработал сразу снова. None — вакансии нет или она не в
    статусе hidden."""
    v = await s.get(Vacancy, vacancy_id)
    if v is None or v.status != "hidden":
        return None
    v.status = "approved"
    await close_vacancy_reports(s, vacancy_id)
    await s.flush()
    return v


# F6: лёгкие колонки вакансии, нужные для матчинга (candidate_matches).
# Раньше лента и дайджесты на КАЖДОГО пользователя грузили ORM-строки ВСЕХ
# вакансий окна целиком (description до пары КБ, skills, контакты), чтобы
# отфильтровать роль/грейд в Python. Теперь шаг 1 — лёгкий SELECT этих
# колонок, шаг 2 — полные строки только для страницы, которая реально
# отправляется (аналог лёгкой выборки поиска кандидатов из E-фикса).
_VAC_MATCH_COLS = (Vacancy.id, Vacancy.roles, Vacancy.grade,
                   Vacancy.work_format, Vacancy.salary, Vacancy.approved_at,
                   Vacancy.location)  # v2.2 T7: локация — для гео-фильтра


async def _matched_vacancy_page(s, cand, cond, *, limit: int, offset: int = 0,
                                exclude_ids: set[int] | None = None,
                                until: datetime | None = None,
                                ) -> tuple[list[Vacancy], int]:
    """Общий движок week_vacancies/digest_vacancies (F6).

    Матчинг (candidate_matches) идёт в Python по лёгким строкам (Row
    поддерживает доступ по атрибутам), полные ORM-строки догружаются одним
    IN-запросом только для страницы. Порядок и состав результата — как у
    старой реализации.

    v1.7 T5: until — верхняя граница окна по approved_at (включительно):
    лента листается по СТАБИЛЬНОМУ срезу (anchor), и вакансия, одобренная
    между страницами, не сдвигает выдачу — без дублей и пропусков."""
    if until is not None:
        cond = and_(cond, Vacancy.approved_at <= until)
    q = (
        select(*_VAC_MATCH_COLS)
        .where(Vacancy.status == "approved", cond)
        .order_by(Vacancy.approved_at.desc())
    )
    rows = (await s.execute(q)).all()
    excl = exclude_ids or set()
    matched = [r for r in rows
               if r.id not in excl and candidate_matches(cand, r)]
    page_ids = [r.id for r in matched[offset:offset + limit]]
    if not page_ids:
        return [], len(matched)
    by_id = {v.id: v for v in await s.scalars(
        select(Vacancy).where(Vacancy.id.in_(page_ids)))}
    return [by_id[i] for i in page_ids if i in by_id], len(matched)


async def week_vacancies(s, cand: CandidateProfile, *, limit: int,
                         offset: int = 0, exclude_ids: set[int] | None = None,
                         until: datetime | None = None,
                         ) -> tuple[list[Vacancy], int]:
    """Вакансии за неделю под профиль кандидата (+сколько всего).

    Окно — по approved_at (P0-5): вакансия из канала могла быть опубликована
    неделю назад, а одобрена модератором только вчера — она должна попасть
    в ленту (TTL всё равно отсчитывается от posted_at).
    F6: полные строки — только для страницы (лёгкий шаг матчинга).
    v1.7 T5: until — стабильный срез ленты (anchor): одобренная между
    страницами вакансия не даёт дублей и пропусков."""
    since = utcnow() - timedelta(days=7)
    return await _matched_vacancy_page(
        s, cand, Vacancy.approved_at >= since,
        limit=limit, offset=offset, exclude_ids=exclude_ids, until=until)


async def digest_vacancies(s, cand: CandidateProfile, since: datetime,
                           limit: int, offset: int = 0,
                           ) -> tuple[list[Vacancy], int]:
    """Дайджест: одобренные с момента since, подходящие, ЕЩЁ НЕ ОТПРАВЛЕННЫЕ.

    P0-5: фильтр по approved_at (не posted_at — ручная модерация откладывает
    дату); уже отправленное исключается в SQL (NOT EXISTS) ДО LIMIT — раньше
    лимит съедался отправленными и дайджест терял вакансии молча.
    F6: полные строки — только для страницы (лёгкий шаг матчинга).
    Возвращает (страница, всего подходящих).
    """
    sent_exists = (
        select(SentVacancy.vacancy_id)
        .where(SentVacancy.user_id == cand.user_id,
               SentVacancy.vacancy_id == Vacancy.id)
        .exists()
    )
    return await _matched_vacancy_page(
        s, cand, and_(Vacancy.approved_at >= since, ~sent_exists),
        limit=limit, offset=offset)


# v1.7 T8: потолок выдачи явного поиска вакансий — как у поиска кандидатов
SEARCH_VACANCIES_MAX = 100


async def liked_vacancies(s, user_id: int, *, limit: int,
                          offset: int) -> tuple[list[Vacancy], int]:
    """v1.7 T9: «Понравившиеся вакансии» — лайкнутые пользователем,
    свежие по времени лайка.

    Только approved (скрытые/закрытые/удалённые по TTL выпадают);
    сортировка VacancyLike.created_at DESC — последний лайк сверху.
    Возвращает (страница, всего)."""
    likes_cond = (VacancyLike.user_id == user_id,
                  Vacancy.status == "approved")
    total = int(await s.scalar(
        select(func.count()).select_from(VacancyLike)
        .join(Vacancy, Vacancy.id == VacancyLike.vacancy_id)
        .where(*likes_cond)) or 0)
    q = (select(Vacancy)
         .join(VacancyLike, VacancyLike.vacancy_id == Vacancy.id)
         .where(*likes_cond)
         .order_by(VacancyLike.created_at.desc())
         .offset(offset).limit(limit))
    return list(await s.scalars(q)), total


async def search_vacancies(s, words: list[str], *, ttl_days: int,
                           limit: int, offset: int,
                           until: datetime | None) -> tuple[list[Vacancy], int]:
    """v1.7 T8: явный поиск вакансий по словам (/find).

    Слова ищутся в title/company/description (lower LIKE, каждое слово —
    во всех трёх полях через OR; % и _ экранируются ровно как в
    _search_ids_stmt). Условия: approved, свежесть по posted_at (TTL),
    approved_at <= until (стабильный срез страницы — как anchor ленты T5).
    Профиль кандидата НЕ учитывается — это явный запрос. Сортировка
    approved_at DESC, id DESC. Возвращает (страница, всего); total
    ограничен потолком SEARCH_VACANCIES_MAX, offset+limit за потолок не
    выходят (пустая страница вместо выхода за границу)."""
    q = select(Vacancy).where(
        Vacancy.status == "approved",
        Vacancy.posted_at >= utcnow() - timedelta(days=ttl_days))
    if until is not None:
        q = q.where(Vacancy.approved_at <= until)
    for w in words:
        # B9: % и _ — служебные символы LIKE, экранируем (как в поиске анкет);
        # слово приводим к нижнему регистру сами: в SQLite LIKE регистронезависим
        # и без этого, а в PostgreSQL — чувствителен (lower() на колонке мало)
        esc = (w.lower().replace("\\", "\\\\").replace("%", "\\%")
               .replace("_", "\\_"))
        like = f"%{esc}%"
        q = q.where(
            func.lower(Vacancy.title).like(like, escape="\\")
            | func.lower(Vacancy.company).like(like, escape="\\")
            | func.lower(Vacancy.description).like(like, escape="\\"))
    total = int(await s.scalar(
        select(func.count()).select_from(q.subquery())) or 0)
    total = min(total, SEARCH_VACANCIES_MAX)
    # offset+limit не выходят за потолок выдачи
    offset = max(0, min(offset, SEARCH_VACANCIES_MAX))
    page_limit = max(0, min(limit, SEARCH_VACANCIES_MAX - offset))
    if page_limit == 0:
        return [], total
    rows = list(await s.scalars(
        q.order_by(Vacancy.approved_at.desc(), Vacancy.id.desc())
        .offset(offset).limit(page_limit)))
    return rows, total


# T4: у asyncpg предел 32767 параметров на запрос — длинный IN(...) после
# долгого простоя воркера падает. Четыре DELETE режем на куски по 1000 id
_IN_CHUNK = 1000


def _chunks(seq: list, n: int) -> list[list]:
    """Разбить последовательность на куски по n (последний — остаток)."""
    step = max(1, n)
    return [seq[i:i + step] for i in range(0, len(seq), step)]


async def delete_expired_vacancies(s, ttl_days: int,
                                   tombstone_days: int = 90) -> int:
    """Вакансии старше ttl_days (любого статуса) + их лайки/репорты/доставка.

    Перед удалением external_id фиксируем в seen_external_ids (надгробие):
    вакансия, всё ещё висящая в каталоге источника, не должна вернуться.
    Заодно чистим надгробия старше tombstone_days. Возвращает число
    удалённых вакансий.

    T4: DELETE идут кусками по _IN_CHUNK id — у asyncpg предел 32767
    параметров на запрос, а список id может быть больше (списки лайков,
    доставок и репортов растут вместе с вакансиями).
    """
    border = utcnow() - timedelta(days=ttl_days)
    rows = (await s.execute(
        select(Vacancy.id, Vacancy.external_id).where(Vacancy.posted_at < border))).all()
    if rows:
        # A3: надгробия — без N+1: по одному SELECT существующих external_id
        # на кусок и один flush на весь проход (раньше s.get на каждую
        # вакансию давал по запросу на удаляемую строку)
        graves: list[SeenExternalId] = []
        for chunk in _chunks(list(rows), _IN_CHUNK):
            existing = set(await s.scalars(
                select(SeenExternalId.external_id).where(
                    SeenExternalId.external_id.in_(
                        [ext for _, ext in chunk]))))
            graves.extend(SeenExternalId(external_id=ext)
                          for _, ext in chunk if ext not in existing)
        s.add_all(graves)
        await s.flush()
        for chunk in _chunks([vid for vid, _ in rows], _IN_CHUNK):
            # v1.4: отклики ссылаются на вакансии FK — в PG их надо снять
            # раньше самих вакансий (порядок стирания хвостов)
            await s.execute(delete(VacancyApplication).where(
                VacancyApplication.vacancy_id.in_(chunk)))
            await s.execute(delete(SentVacancy).where(SentVacancy.vacancy_id.in_(chunk)))
            await s.execute(delete(VacancyLike).where(VacancyLike.vacancy_id.in_(chunk)))
            await s.execute(delete(VacancyReport).where(VacancyReport.vacancy_id.in_(chunk)))
            await s.execute(delete(Vacancy).where(Vacancy.id.in_(chunk)))
    # надгробия старше tombstone_days: источник давно обновился, можно забыть
    ts_border = utcnow() - timedelta(days=tombstone_days)
    await s.execute(delete(SeenExternalId).where(SeenExternalId.seen_at < ts_border))
    return len(rows)


# ---------------------------------------------------------------- отклики (v1.4)


async def add_application(s, user_id: int, vacancy_id: int) -> bool:
    """Записать отклик кандидата на вакансию рекрутера.

    Вставка в savepoint: IntegrityError (составной PK — повторный отклик
    или гонка двух тапов) откатывает только вставку, не внешнюю
    транзакцию. False — отклик уже был."""
    try:
        async with s.begin_nested():
            s.add(VacancyApplication(user_id=user_id, vacancy_id=vacancy_id))
            await s.flush()
        return True
    except IntegrityError:
        return False


async def has_applied(s, user_id: int, vacancy_id: int) -> bool:
    return await s.get(VacancyApplication, (user_id, vacancy_id)) is not None


async def applications_today(s, user_id: int) -> int:
    """Отклики пользователя за последние 24 часа (дневной лимит)."""
    border = utcnow() - timedelta(hours=24)
    return int(await s.scalar(
        select(func.count()).select_from(VacancyApplication)
        .where(VacancyApplication.user_id == user_id,
               VacancyApplication.created_at >= border)) or 0)


async def application_counts(s, vacancy_ids: list[int]) -> dict[int, int]:
    """Число откликов по списку вакансий одним запросом (GROUP BY)."""
    if not vacancy_ids:
        return {}
    rows = (await s.execute(
        select(VacancyApplication.vacancy_id, func.count())
        .where(VacancyApplication.vacancy_id.in_(vacancy_ids))
        .group_by(VacancyApplication.vacancy_id))).all()
    return {vid: int(cnt or 0) for vid, cnt in rows}


# v1.8 T6: допустимые переходы статуса отклика — из new/viewed в
# viewed/invited/declined; invited/declined терминальны
_APP_STATUS_FROM = ("new", "viewed")
_APP_STATUS_TO = ("viewed", "invited", "declined")


async def set_application_status(s, vacancy_id: int, user_id: int,
                                 status: str) -> bool:
    """v1.8 T6: сменить статус отклика. True — переход применён.

    Допустим только переход из new/viewed в viewed/invited/declined;
    повторное решение (статус уже invited/declined) возвращает False.
    Для invited/declined пишется decided_at.
    """
    app = await s.get(VacancyApplication, (user_id, vacancy_id))
    if app is None:
        return False
    if app.status not in _APP_STATUS_FROM or status not in _APP_STATUS_TO:
        return False
    app.status = status
    if status in ("invited", "declined"):
        app.decided_at = utcnow()
    return True


async def vacancy_applications(s, vacancy_id: int, *, limit: int,
                               offset: int
                               ) -> tuple[list[CandidateProfile], dict[int, str], int]:
    """v1.8 T6: кандидаты, откликнувшиеся на вакансию, и их статусы.

    Тот же предикат видимости, что в visible_candidates (active +
    searchable + не blocked/banned): скрывшийся кандидат не светится
    рекрутеру. Сортировка по времени отклика (created_at DESC), total
    считается с этим же предикатом. Возвращает (анкеты, {user_id:
    статус}, всего)."""
    vis = (CandidateProfile.active.is_(True),
           CandidateProfile.searchable.is_(True),
           User.blocked.is_(False), User.banned.is_(False))
    rows = list(await s.scalars(
        select(CandidateProfile)
        .join(VacancyApplication, VacancyApplication.user_id
              == CandidateProfile.user_id)
        .join(User, User.id == CandidateProfile.user_id)
        .where(VacancyApplication.vacancy_id == vacancy_id, *vis)
        .order_by(VacancyApplication.created_at.desc())
        .offset(max(0, offset)).limit(max(0, limit))))
    # статусы берём вторым запросом по id страницы (первый JOIN вернул
    # только анкеты; статус живёт в vacancy_applications)
    statuses: dict[int, str] = {}
    if rows:
        st_rows = (await s.execute(
            select(VacancyApplication.user_id, VacancyApplication.status)
            .where(VacancyApplication.vacancy_id == vacancy_id,
                   VacancyApplication.user_id.in_([c.user_id for c in rows]))
        )).all()
        statuses = {uid: st for uid, st in st_rows}
    total = int(await s.scalar(
        select(func.count()).select_from(VacancyApplication)
        .join(CandidateProfile, CandidateProfile.user_id
              == VacancyApplication.user_id)
        .join(User, User.id == VacancyApplication.user_id)
        .where(VacancyApplication.vacancy_id == vacancy_id, *vis)) or 0)
    return rows, statuses, total


# ---------------------------------------------------------------- лайки / репорты


async def toggle_vacancy_like(s, user_id: int, vacancy_id: int) -> tuple[bool, int]:
    """Переключить лайк. Возвращает (теперь_лайкнута, всего_лайков)."""
    like = await s.get(VacancyLike, (user_id, vacancy_id))
    if like:
        await s.delete(like)
        liked = False
    else:
        s.add(VacancyLike(user_id=user_id, vacancy_id=vacancy_id))
        liked = True
    await s.flush()
    count = await s.scalar(
        select(func.count()).select_from(VacancyLike)
        .where(VacancyLike.vacancy_id == vacancy_id))
    return liked, int(count or 0)


async def toggle_resume_like(s, recruiter_id: int, candidate_id: int) -> tuple[bool, int]:
    like = await s.get(ResumeLike, (recruiter_id, candidate_id))
    if like:
        await s.delete(like)
        liked = False
    else:
        s.add(ResumeLike(recruiter_id=recruiter_id, candidate_id=candidate_id))
        liked = True
    await s.flush()
    count = await s.scalar(
        select(func.count()).select_from(ResumeLike)
        .where(ResumeLike.candidate_id == candidate_id))
    return liked, int(count or 0)


async def add_vacancy_report(s, user_id: int, vacancy_id: int,
                            reason: str) -> VacancyReport | None:
    """Новый репорт на вакансию. None — от этого пользователя на эту вакансию
    уже есть нерешённый репорт (спам репортами запрещён)."""
    dup = await s.scalar(select(VacancyReport.id).where(
        VacancyReport.user_id == user_id,
        VacancyReport.vacancy_id == vacancy_id,
        VacancyReport.resolved.is_(False)))
    if dup:
        return None
    rep = VacancyReport(user_id=user_id, vacancy_id=vacancy_id, reason=reason[:250])
    s.add(rep)
    await s.flush()
    return rep


async def add_resume_report(s, reporter_id: int, candidate_id: int,
                            reason: str) -> ResumeReport | None:
    """Новый репорт на анкету. None — дубликат от того же пользователя."""
    dup = await s.scalar(select(ResumeReport.id).where(
        ResumeReport.reporter_id == reporter_id,
        ResumeReport.candidate_id == candidate_id,
        ResumeReport.resolved.is_(False)))
    if dup:
        return None
    rep = ResumeReport(reporter_id=reporter_id, candidate_id=candidate_id,
                       reason=reason[:250])
    s.add(rep)
    await s.flush()
    return rep


async def unresolved_vacancy_reporters(s, vacancy_id: int,
                                      *, ignore_user: int | None = None) -> int:
    """Сколько разных пользователей оставили нерешённые репорты.

    B7: жалобы автора самой вакансии (накрутка конкурентом в обе стороны)
    не считаются — ignore_user."""
    q = select(func.count(func.distinct(VacancyReport.user_id))).where(
        VacancyReport.vacancy_id == vacancy_id,
        VacancyReport.resolved.is_(False))
    if ignore_user is not None:
        q = q.where(VacancyReport.user_id != ignore_user)
    return int(await s.scalar(q) or 0)


async def close_vacancy_reports(s, vacancy_id: int) -> int:
    """Закрыть все нерешённые репорты вакансии. Возвращает число закрытых."""
    res = await s.execute(
        update(VacancyReport)
        .where(VacancyReport.vacancy_id == vacancy_id,
               VacancyReport.resolved.is_(False))
        .values(resolved=True))
    return int(res.rowcount or 0)


async def close_resume_reports(s, candidate_id: int) -> int:
    """Закрыть все нерешённые репорты на кандидата. Возвращает число закрытых."""
    res = await s.execute(
        update(ResumeReport)
        .where(ResumeReport.candidate_id == candidate_id,
               ResumeReport.resolved.is_(False))
        .values(resolved=True))
    return int(res.rowcount or 0)


async def my_favorites(s, recruiter_id: int) -> list[CandidateProfile]:
    """Избранные кандидаты рекрутера (свежие первыми).

    v1.2: анкеты, скрытые от рекрутеров (searchable=0) или выключенные
    (active=0), в избранном больше не показываются и не открываются —
    кандидат вправе уйти из поля зрения в любой момент."""
    q = (
        select(CandidateProfile)
        .join(ResumeLike, ResumeLike.candidate_id == CandidateProfile.user_id)
        .where(ResumeLike.recruiter_id == recruiter_id,
               CandidateProfile.active.is_(True),
               CandidateProfile.searchable.is_(True))
        .order_by(ResumeLike.created_at.desc())
    )
    return list(await s.scalars(q))


async def open_vacancy_reports(s, limit: int = 20) -> list[tuple[VacancyReport, Vacancy]]:
    out = []
    q = (
        select(VacancyReport, Vacancy)
        .join(Vacancy, Vacancy.id == VacancyReport.vacancy_id)
        .where(VacancyReport.resolved.is_(False))
        .order_by(VacancyReport.created_at.desc())
        .limit(limit)
    )
    for rep, vac in (await s.execute(q)).all():
        out.append((rep, vac))
    return out


async def open_resume_reports(
        s, limit: int = 20) -> list[tuple[ResumeReport, CandidateProfile]]:
    """Нерешённые репорты на анкеты (с профилями кандидатов)."""
    q = (
        select(ResumeReport, CandidateProfile)
        .join(CandidateProfile, CandidateProfile.user_id == ResumeReport.candidate_id)
        .where(ResumeReport.resolved.is_(False))
        .order_by(ResumeReport.created_at.desc())
        .limit(limit)
    )
    return [(rep, cand) for rep, cand in (await s.execute(q)).all()]


# ---------------------------------------------------------------- доставка


async def sent_ids(s, user_id: int, vacancy_ids: list[int]) -> set[int]:
    if not vacancy_ids:
        return set()
    q = select(SentVacancy.vacancy_id).where(
        SentVacancy.user_id == user_id, SentVacancy.vacancy_id.in_(vacancy_ids))
    return set(await s.scalars(q))


async def sent_map(s, user_ids: list[int],
                   vacancy_ids: list[int]) -> dict[int, set[int]]:
    """Какие вакансии уже отправлены каким пользователям — ОДИН запрос
    на пачку пользователей (B1: раньше по два запроса на каждого
    кандидата каждую минуту)."""
    out: dict[int, set[int]] = {uid: set() for uid in user_ids}
    if not user_ids or not vacancy_ids:
        return out
    rows = (await s.execute(
        select(SentVacancy.user_id, SentVacancy.vacancy_id).where(
            SentVacancy.user_id.in_(user_ids),
            SentVacancy.vacancy_id.in_(vacancy_ids)))).all()
    for uid, vid in rows:
        out.setdefault(uid, set()).add(vid)
    return out


async def instant_day_counts(s, user_ids: list[int],
                             since: datetime) -> dict[int, int]:
    """Сколько инстант-карточек ушло каждому пользователю с момента since —
    один GROUP BY запрос на пачку (B1).

    v2.2 T8: считаются и доставки по подпискам (via='search') — дневной
    лимит INSTANT_MAX_PER_DAY общий для всей мгновенной доставки."""
    if not user_ids:
        return {}
    rows = (await s.execute(
        select(SentVacancy.user_id, func.count())
        .where(SentVacancy.user_id.in_(user_ids),
               SentVacancy.via.in_(("instant", "search")),
               SentVacancy.sent_at >= since)
        .group_by(SentVacancy.user_id))).all()
    return {uid: int(cnt or 0) for uid, cnt in rows}


# ---------------------------------------------------------------- подписки на запросы (v2.2 T8)


async def add_saved_search(s, user_id: int, query: str,
                           max_count: int) -> str:
    """Добавить подписку на поисковый запрос: 'ok' | 'dup' | 'limit'.

    query — нормализованный (слова в нижнем регистре через пробел).
    Сначала дубль, потом лимит: «Уже отслеживаете» понятнее «Максимум
    N», когда лимит исчерпан повтором существующего запроса."""
    exists = await s.scalar(select(SavedSearch.id).where(
        SavedSearch.user_id == user_id, SavedSearch.query == query))
    if exists:
        return "dup"
    count = await s.scalar(select(func.count()).select_from(SavedSearch)
                           .where(SavedSearch.user_id == user_id))
    if (count or 0) >= max_count:
        return "limit"
    s.add(SavedSearch(user_id=user_id, query=query[:128]))
    await s.flush()
    return "ok"


async def list_saved_searches(s, user_id: int) -> list[SavedSearch]:
    """Подписки пользователя, старые первыми."""
    return list(await s.scalars(select(SavedSearch)
                                .where(SavedSearch.user_id == user_id)
                                .order_by(SavedSearch.id)))


async def delete_saved_search(s, user_id: int, search_id: int) -> bool:
    """Удалить подписку (только свою). False — не найдена."""
    ss = await s.get(SavedSearch, search_id)
    if ss is None or ss.user_id != user_id:
        return False
    await s.delete(ss)
    await s.flush()
    return True


async def saved_search_subscribers(s) -> list[tuple[int, str]]:
    """Активные подписчики: (user_id, запрос) — только с активным профилем
    кандидата и не заблокированные/забаненные (v2.2 T8)."""
    rows = (await s.execute(
        select(SavedSearch.user_id, SavedSearch.query)
        .join(CandidateProfile,
              CandidateProfile.user_id == SavedSearch.user_id)
        .join(User, User.id == SavedSearch.user_id)
        .where(CandidateProfile.active.is_(True),
               User.blocked.is_(False), User.banned.is_(False))
        .order_by(SavedSearch.user_id, SavedSearch.id))).all()
    return [(r[0], r[1]) for r in rows]


async def add_sent(s, user_id: int, vacancy_id: int, via: str = "instant") -> None:
    s.add(SentVacancy(user_id=user_id, vacancy_id=vacancy_id, via=via))
    await s.flush()


async def sent_via_count(s, user_id: int, via: str, since: datetime) -> int:
    """Сколько карточек ушло пользователю через via с момента since
    (лимиты мгновенной доставки — INSTANT_MAX_PER_DAY)."""
    return int(await s.scalar(
        select(func.count()).select_from(SentVacancy).where(
            SentVacancy.user_id == user_id, SentVacancy.via == via,
            SentVacancy.sent_at >= since)) or 0)


async def mark_digest_done(s, user_ids: list[int]) -> None:
    if not user_ids:
        return
    await s.execute(
        update(CandidateProfile)
        .where(CandidateProfile.user_id.in_(user_ids))
        .values(last_digest_at=utcnow()))


# ---------------------------------------------------------------- kv / планировщик


async def kv_get(s, key: str) -> str | None:
    return await s.scalar(select(KV.value).where(KV.key == key))


async def kv_set(s, key: str, value: str) -> None:
    kv = await s.get(KV, key)
    if kv is None:
        s.add(KV(key=key, value=value))
    else:
        kv.value = value
    await s.flush()


async def kv_del(s, key: str) -> None:
    await s.execute(delete(KV).where(KV.key == key))


# ---------------------------------------------------------------- чистка kv (v1.3)

# сколько дней живёт флаг «рекрутеру уже отправляли уведомление о лайке»
RLIKE_NOTIFY_TTL_DAYS = 30


def _is_iso_date(value: str) -> bool:
    """Строго дата YYYY-MM-DD (ключи/значения kv датируются по МСК)."""
    if len(value) != 10 or value[4] != "-" or value[7] != "-":
        return False
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return False
    return True


async def cleanup_kv(s, today: str | None = None) -> int:
    """Суточная чистка kv: протухшие дневные счётчики и флаги по удалённым
    строкам. Возвращает число удалённых ключей.

    v1.3: kv росла бесконечно — search:*/rlike_n:* (дата в ключе),
    paid:* (дата МСК в значении), rlike_notified:* (значение — дата,
    TTL RLIKE_NOTIFY_TTL_DAYS; старые значения «1» — легаси, чистятся)
    и exp_warn:*/chan_alerted:* (вакансия/канал удалены — флаг больше
    не нужен) никогда не удалялись. today — дата МСК (для тестов).
    v2.0 T5: к дневным счётчикам добавлен префикс capnote: (заметки о
    дневном лимите мгновенной доставки, capnote:<uid>:<дата МСК>).
    """
    today = today or _msk_date()
    ttl_border = (datetime.strptime(today, "%Y-%m-%d")
                  - timedelta(days=RLIKE_NOTIFY_TTL_DAYS)).strftime("%Y-%m-%d")
    rows = (await s.execute(select(KV.key, KV.value))).all()
    stale: list[str] = []
    for key, val in rows:
        if key.startswith(("search:", "rlike_n:", "capnote:")):
            # v2.0 T5: capnote:<uid>:<дата> — как search:/rlike_n:, счётчик
            # прошлого дня никогда больше не читается
            tail = key.rsplit(":", 1)[-1]
            if _is_iso_date(tail) and tail < today:
                stale.append(key)
        elif key.startswith("paid:"):
            # «за этот файл уже платил сегодня» — уже не сегодня
            if _is_iso_date(val) and val < today:
                stale.append(key)
        elif key.startswith("rlike_notified:"):
            if not _is_iso_date(val) or val < ttl_border:
                stale.append(key)
        elif key.startswith("exp_warn:"):
            tail = key.split(":", 1)[1]
            if not tail.isdigit() or await s.get(Vacancy, int(tail)) is None:
                stale.append(key)
        elif key.startswith("chan_alerted:"):
            name = key.split(":", 1)[1]
            if await s.scalar(
                    select(Channel.id).where(Channel.name == name)) is None:
                stale.append(key)
    if stale:
        await s.execute(delete(KV).where(KV.key.in_(stale)))
    return len(stale)


async def delete_stale_fsm(s, days: int = 7) -> int:
    """FSM-записи старше days (брошенные анкеты) — чистим раз в сутки.

    Отдельно от delete_expired_vacancies (A8): fsm_records не связаны с
    вакансиями и не должны зависеть от TTL-уборки."""
    border = utcnow() - timedelta(days=days)
    res = await s.execute(delete(FsmRecord).where(FsmRecord.updated_at < border))
    return int(res.rowcount or 0)


# ---------------------------------------------------------------- каналы


async def list_channels(s, *, enabled: bool | None = None) -> list[Channel]:
    q = select(Channel).order_by(Channel.name)
    if enabled is not None:
        q = q.where(Channel.enabled.is_(enabled))
    return list(await s.scalars(q))


async def add_channel(s, name: str, added_by: int | None = None) -> Channel | None:
    from .parsing import normalize_channel_ref

    name = normalize_channel_ref(name)
    if not name:
        return None
    exists = await s.scalar(select(Channel.id).where(Channel.name == name))
    if exists:
        return None
    ch = Channel(name=name, added_by=added_by)
    s.add(ch)
    await s.flush()
    return ch


async def del_channel(s, name: str) -> bool:
    from .parsing import normalize_channel_ref

    name = normalize_channel_ref(name)
    res = await s.execute(delete(Channel).where(Channel.name == name))
    return bool(res.rowcount)


async def set_channel_cursor(s, name: str, last_post_id: int) -> None:
    await s.execute(
        update(Channel).where(Channel.name == name).values(last_post_id=last_post_id))


async def get_channel(s, name: str) -> Channel | None:
    return await s.scalar(select(Channel).where(Channel.name == name))


async def toggle_channel_enabled(s, name: str) -> Channel | None:
    """Вкл/выкл канал админом. Включение сбрасывает здоровье (E2):
    fail_count/last_error обнуляются, kv-ключ «уже писали» удаляется."""
    ch = await get_channel(s, name)
    if ch is None:
        return None
    ch.enabled = not ch.enabled
    if ch.enabled:
        ch.fail_count = 0
        ch.last_error = ""
        await kv_del(s, f"chan_alerted:{ch.name}")
    await s.flush()
    return ch


async def toggle_channel_auto_approve(s, name: str) -> Channel | None:
    """Переключить автоодобрение вакансий канала (C4)."""
    ch = await get_channel(s, name)
    if ch is None:
        return None
    ch.auto_approve = not ch.auto_approve
    await s.flush()
    return ch


async def channel_fail(s, name: str, error: str, *, max_fails: int = 96) -> None:
    """Неудачное чтение канала: +1 к счётчику, запомнить ошибку; при
    max_fails подряд — выключить канал (здоровье, E2)."""
    ch = await get_channel(s, name)
    if ch is None:
        return
    ch.fail_count = (ch.fail_count or 0) + 1
    ch.last_error = (error or "")[:250]
    if ch.fail_count >= max_fails:
        ch.enabled = False
    await s.flush()


async def channel_ok(s, name: str) -> None:
    """Успешное чтение страницы с постами: сброс счётчика неудач."""
    ch = await get_channel(s, name)
    if ch is None:
        return
    ch.fail_count = 0
    ch.last_error = ""
    ch.last_ok_at = utcnow()
    await s.flush()


async def channel_source_stats(s, days: int = 7) -> dict[str, dict[str, int]]:
    """Вставки вакансий по источникам channel:<name> за days дней (E3).

    Один агрегирующий запрос GROUP BY source, status →
    {source: {"total": N, "approved": A, "rejected": R}}.
    """
    border = utcnow() - timedelta(days=days)
    rows = (await s.execute(
        select(Vacancy.source, Vacancy.status, func.count())
        .where(Vacancy.source.startswith("channel:"),
               Vacancy.created_at >= border)
        .group_by(Vacancy.source, Vacancy.status))).all()
    out: dict[str, dict[str, int]] = {}
    for source, status, cnt in rows:
        bucket = out.setdefault(source, {"total": 0, "approved": 0, "rejected": 0})
        bucket["total"] += int(cnt or 0)
        if status in bucket:
            bucket[status] += int(cnt or 0)
    return out


async def channel_trust_stats(s, channel_name: str, *, days: int) -> tuple[int, float]:
    """v2.0 T6: (решений человека, доля одобрений) по каналу за days дней.

    Считаются только человеческие решения: decided_by IS NOT NULL и != 0 —
    автоодобрения воркера (decided_by=0) на доверие не влияют. Позитив:
    approved/closed, негатив: rejected/hidden. created_at — окно."""
    border = utcnow() - timedelta(days=days)
    rows = (await s.execute(
        select(Vacancy.status, func.count())
        .where(Vacancy.source == f"channel:{channel_name}",
               Vacancy.created_at >= border,
               Vacancy.decided_by.is_not(None),
               Vacancy.decided_by != 0)
        .group_by(Vacancy.status))).all()
    pos = sum(int(cnt or 0) for st, cnt in rows
              if st in ("approved", "closed"))
    neg = sum(int(cnt or 0) for st, cnt in rows
              if st in ("rejected", "hidden"))
    decided = pos + neg
    return decided, (pos / decided if decided else 0.0)


async def channel_trusted(s, channel_name: str, *, days: int,
                          min_decided: int, min_rate: float) -> bool:
    """v2.0 T6: доверен ли канал по истории решений модератора.

    Доверен, если человеческих решений ≥ min_decided И доля одобрений
    ≥ min_rate за последние days дней."""
    decided, rate = await channel_trust_stats(s, channel_name, days=days)
    return decided >= min_decided and rate >= min_rate


# ---------------------------------------------------------------- рассылки


async def create_broadcast(s, admin_id: int, text: str, target: str) -> Broadcast:
    b = Broadcast(admin_id=admin_id, text=text, target=target, status="running")
    s.add(b)
    await s.flush()
    return b


async def update_broadcast(s, broadcast_id: int, *, sent: int, failed: int,
                           status: str | None = None) -> None:
    b = await s.get(Broadcast, broadcast_id)
    if b:
        b.sent, b.failed = sent, failed
        if status:
            b.status = status
        await s.flush()


async def interrupt_broadcasts(s) -> list[Broadcast]:
    """Рассылки в статусе running пометить interrupted (старт после
    рестарта, A6): фоновая задача умерла вместе с процессом. Возвращает
    список прерванных — по ним отправляется уведомление админу."""
    rows = list(await s.scalars(
        select(Broadcast).where(Broadcast.status == "running")))
    for b in rows:
        b.status = "interrupted"
    await s.flush()
    return rows


# ---------------------------------------------------------------- статистика


async def admin_stats(s) -> dict:
    """Статистика для админ-панели. F2: добавлены новые пользователи за
    24ч/7д, верифицированные/заблокированные/забаненные, доставки и лайки
    за 24ч (по каналам доставки).

    v2.2 T9: воронка когорты за 7 дней — started → verified →
    role_chosen → cand_ready → got_vacancy → engaged → returned;
    агрегирующие запросы, по одному на метрику."""
    from datetime import timedelta

    async def _count(model, *conds):
        q = select(func.count()).select_from(model)
        for c in conds:
            q = q.where(c)
        return int(await s.scalar(q) or 0)

    now = utcnow()
    sent_24h = int(await s.scalar(
        select(func.count()).select_from(SentVacancy).where(
            SentVacancy.sent_at >= now - timedelta(hours=24))) or 0)
    # разбивка доставок за 24ч по каналам (instant/daily/weekly/browse)
    via_rows = (await s.execute(
        select(SentVacancy.via, func.count())
        .where(SentVacancy.sent_at >= now - timedelta(hours=24))
        .group_by(SentVacancy.via))).all()
    sent_by_via = {via: int(cnt or 0) for via, cnt in via_rows}

    # C3: пульс воркера — когда последний проход и сколько вставил вакансий
    worker_min_ago: int | None = None
    worker_inserted = 0
    worker_errors = 0
    worker_reasons: dict[str, int] = {}
    hb_raw = await kv_get(s, "worker_heartbeat")
    if hb_raw:
        try:
            hb_dt = datetime.fromisoformat(hb_raw)
            if hb_dt.tzinfo is None:
                hb_dt = hb_dt.replace(tzinfo=timezone.utc)
            worker_min_ago = int(
                (datetime.now(timezone.utc) - hb_dt).total_seconds() // 60)
        except ValueError:
            worker_min_ago = None
    stats_raw = await kv_get(s, "worker_last_stats")
    if stats_raw:
        try:
            parsed_stats = json.loads(stats_raw)
            # v2.6 T3: «groups» — вставки чатов-источников (embed-чтение);
            # старые пульсы без ключа читаем как 0
            worker_inserted = (int(parsed_stats.get("channels", 0))
                               + int(parsed_stats.get("hirify", 0))
                               + int(parsed_stats.get("groups", 0)))
            # v1.7 T2: сколько «ядовитых» постов/карточек упало за последний
            # проход; старые пульсы без ключа errors читаем как 0
            worker_errors = int(parsed_stats.get("errors", 0) or 0)
            # v1.8 T5: причины пропуска постов последнего прохода; старые
            # пульсы без ключа reasons читаем как пустой словарь
            raw_reasons = parsed_stats.get("reasons") or {}
            if isinstance(raw_reasons, dict):
                worker_reasons = {
                    str(k): int(v) for k, v in raw_reasons.items()
                    if isinstance(v, (int, float))}
        except (ValueError, TypeError):
            worker_inserted = 0
            worker_errors = 0
            worker_reasons = {}

    # v2.2 T9: воронка когорты за 7 дней — агрегирующие запросы по одному
    # на метрику: старт → верификация → выбор роли → готовый кандидат →
    # получил вакансию → вовлёкся (лайк/отклик) → вернулся через сутки+
    cohort_since = now - timedelta(days=7)
    funnel = {
        "started": await _count(User, User.created_at >= cohort_since),
        "verified": await s.scalar(
            select(func.count()).select_from(User).where(
                User.created_at >= cohort_since,
                User.verified_at.is_not(None))),
        "role_chosen": await s.scalar(
            select(func.count()).select_from(User).where(
                User.created_at >= cohort_since,
                or_(User.id.in_(select(CandidateProfile.user_id)),
                    User.id.in_(select(RecruiterProfile.user_id))))),
        "cand_ready": await s.scalar(
            select(func.count()).select_from(User).where(
                User.created_at >= cohort_since,
                User.id.in_(select(CandidateProfile.user_id).where(
                    or_(func.json_array_length(CandidateProfile.roles) > 0,
                        CandidateProfile.want_all.is_(True)))))),
        "got_vacancy": await s.scalar(
            select(func.count()).select_from(User).where(
                User.created_at >= cohort_since,
                User.id.in_(select(SentVacancy.user_id)))),
        "engaged": await s.scalar(
            select(func.count()).select_from(User).where(
                User.created_at >= cohort_since,
                or_(User.id.in_(select(VacancyLike.user_id)),
                    User.id.in_(select(VacancyApplication.user_id))))),
    }
    # вернулись: last_seen на сутки позже создания (created_at наивный UTC).
    # Арифметика дат по-диалектно: PostgreSQL умеет timestamp + interval,
    # SQLite хранит даты строками и молча КОНКАТЕНИРУЕТ timedelta — поэтому
    # там julianday (разница в днях), на PostgreSQL — честный интервал
    if s.bind is not None and s.bind.dialect.name == "sqlite":
        returned_cond = (
            func.julianday(User.last_seen) - func.julianday(User.created_at)
            >= 1)
    else:
        returned_cond = User.last_seen >= User.created_at + timedelta(days=1)
    funnel["returned"] = await s.scalar(
        select(func.count()).select_from(User).where(
            User.created_at >= cohort_since, returned_cond))

    # v2.0 T4: пульс бота — когда последний раз тикнул планировщик
    # (зеркально worker_min_ago)
    bot_min_ago: int | None = None
    bot_raw = await kv_get(s, "bot_heartbeat")
    if bot_raw:
        try:
            bot_dt = datetime.fromisoformat(bot_raw)
            if bot_dt.tzinfo is None:
                bot_dt = bot_dt.replace(tzinfo=timezone.utc)
            bot_min_ago = int(
                (datetime.now(timezone.utc) - bot_dt).total_seconds() // 60)
        except ValueError:
            bot_min_ago = None

    return {
        "users": await _count(User, User.blocked.is_(False)),
        "users_new_24h": await _count(
            User, User.created_at >= now - timedelta(hours=24)),
        "users_new_7d": await _count(
            User, User.created_at >= now - timedelta(days=7)),
        "verified": await _count(User, User.verified_at.is_not(None)),
        "blocked": await _count(User, User.blocked.is_(True)),
        "banned": await _count(User, User.banned.is_(True)),
        "candidates": await _count(CandidateProfile, CandidateProfile.active.is_(True)),
        "candidates_off": await _count(CandidateProfile, CandidateProfile.active.is_(False)),
        # v1.2: активные, но скрытые от рекрутеров (searchable=0)
        "candidates_hidden": await _count(
            CandidateProfile, CandidateProfile.active.is_(True),
            CandidateProfile.searchable.is_(False)),
        "recruiters": await _count(RecruiterProfile, RecruiterProfile.active.is_(True)),
        "recruiters_off": await _count(RecruiterProfile, RecruiterProfile.active.is_(False)),
        "vac_pending": await _count(Vacancy, Vacancy.status == "pending"),
        "vac_approved": await _count(Vacancy, Vacancy.status == "approved"),
        "vac_rejected": await _count(Vacancy, Vacancy.status == "rejected"),
        "vac_likes": await _count(VacancyLike),
        "likes_24h": await _count(
            VacancyLike, VacancyLike.created_at >= now - timedelta(hours=24)),
        "resume_likes": await _count(ResumeLike),
        "reports": await _count(VacancyReport, VacancyReport.resolved.is_(False))
        + await _count(ResumeReport, ResumeReport.resolved.is_(False)),
        "channels": await _count(Channel, Channel.enabled.is_(True)),
        "sent_24h": sent_24h,
        "sent_by_via": sent_by_via,
        "funnel": funnel,
        "worker_min_ago": worker_min_ago,
        "worker_inserted": worker_inserted,
        "worker_errors": worker_errors,
        # v1.8 T5: причины пропуска постов последнего прохода воркера
        "worker_reasons": worker_reasons,
        # v2.0 T4: пульс бота
        "bot_min_ago": bot_min_ago,
    }
