"""Слой доступа к данным: все запросы в одном модуле (async SQLAlchemy).

Функции принимают AsyncSession — транзакциями управляют вызывающие.
Фильтры по JSON-полям (roles/levels) делаем в Python: объёмы в тысячи
записей это позволяет, а переносимость SQLite/PostgreSQL сохраняем.
"""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from .models import (
    Broadcast, CandidateProfile, Channel, KV, ResumeLike, ResumeReport,
    RecruiterProfile, SeenExternalId, SentVacancy, User, Vacancy, VacancyLike,
    VacancyReport, utcnow,
)
from .parsing import ParsedVacancy
from .roles import match_candidate, tag_vacancy_roles


# ---------------------------------------------------------------- пользователи


async def upsert_user(s, user_id: int, username: str = "", first_name: str = "",
                      is_admin: bool = False) -> User:
    u = await s.get(User, user_id)
    if u is None:
        u = User(id=user_id, username=username or "", first_name=first_name or "",
                 is_admin=is_admin)
        s.add(u)
    else:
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


async def set_banned(s, user_id: int, banned: bool = True) -> bool:
    """Настоящий бан админом (P0-4). False — пользователя нет в БД."""
    u = await s.get(User, user_id)
    if u is None:
        return False
    u.banned = banned
    await s.flush()
    return True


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
    c = await s.get(CandidateProfile, user_id)
    if c is None:
        c = CandidateProfile(user_id=user_id)
        s.add(c)
    for k, v in fields.items():
        if hasattr(c, k):
            setattr(c, k, v)
    await s.flush()
    return c


async def get_candidate(s, user_id: int) -> CandidateProfile | None:
    return await s.get(CandidateProfile, user_id)


async def toggle_candidate_active(s, user_id: int) -> bool | None:
    """Вкл/выкл видимость профиля. Возвращает новое состояние (None — профиля нет)."""
    c = await s.get(CandidateProfile, user_id)
    if c is None:
        return None
    c.active = not c.active
    await s.flush()
    return c.active


def candidate_matches(c: CandidateProfile, v: Vacancy) -> bool:
    return match_candidate(c.roles or [], c.levels or [], bool(c.want_all),
                           v.roles or [], v.grade or "")


async def search_candidates(s, words: list[str], *, role: str = "",
                            level: str = "", country: str = "",
                            only_photo: bool = False, limit: int = 50,
                            ) -> list[CandidateProfile]:
    """Поиск кандидатов: слова (title/about/company), роль, уровень, страна, фото.

    Профили неактивные и без about не показываем. Роли/уровни — Python-фильтр.
    """
    q = (
        select(CandidateProfile)
        .join(User, User.id == CandidateProfile.user_id)
        .where(CandidateProfile.active.is_(True), User.blocked.is_(False),
               User.banned.is_(False))
    )
    if words:
        for w in words:
            like = f"%{w.lower()}%"
            q = q.where(func.lower(CandidateProfile.title).like(like)
                        | func.lower(CandidateProfile.about).like(like)
                        | func.lower(func.coalesce(CandidateProfile.links, "")).like(like))
    if country:
        q = q.where(func.lower(CandidateProfile.country).like(f"%{country.lower()}%"))
    if only_photo:
        # фильтр в SQL: не тянем deferred-блобы ради проверки
        q = q.where(or_(CandidateProfile.photo_file_id != "",
                        CandidateProfile.photo_blob.is_not(None)))
    rows = await s.scalars(q)
    out: list[CandidateProfile] = []
    for c in rows:
        if not (c.title or c.about):
            continue
        if role and role not in (c.roles or []):
            continue
        if level and level not in (c.levels or []):
            continue
        out.append(c)
        if len(out) >= limit:
            break
    return out


async def candidates_for_instant(s) -> list[CandidateProfile]:
    """Активные кандидаты с мгновенной доставкой (матчинг — на стороне вызывающего)."""
    q = (
        select(CandidateProfile)
        .join(User, User.id == CandidateProfile.user_id)
        .where(CandidateProfile.active.is_(True), User.blocked.is_(False),
               User.banned.is_(False),
               CandidateProfile.frequency == "instant")
    )
    return list(await s.scalars(q))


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


async def toggle_recruiter_active(s, user_id: int) -> bool | None:
    r = await s.get(RecruiterProfile, user_id)
    if r is None:
        return None
    r.active = not r.active
    await s.flush()
    return r.active


# ---------------------------------------------------------------- вакансии


async def insert_parsed_vacancy(s, pv: ParsedVacancy) -> Vacancy | None:
    """Новая вакансия из воркера/рекрутера. None — дубликат.

    Дубликат определяется по external_id среди живых вакансий И надгробий
    (TTL-удалённые из каталога возвращаться не должны). Гонку «проверили —
    вставили» между двумя воркерами ловит savepoint: IntegrityError по
    unique-индексу откатывает только вставку, сессия остаётся рабочей.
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
    v = Vacancy(
        source=pv.source or "unknown",
        external_id=pv.external_id,
        # отпечаток содержимого: одна и та же вакансия из разных источников
        fingerprint=_fingerprint(pv),
        title=(pv.title or "")[:250],
        company=(pv.company or "")[:120],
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
    try:
        async with s.begin_nested():
            s.add(v)
            await s.flush()
    except IntegrityError:
        return None  # дубликат пролез мимо проверки (гонка) — не ошибка
    return v


def _fingerprint(pv: ParsedVacancy) -> str:
    """Хэш содержимого вакансии — для поиска дублей между источниками."""
    raw = "\n".join((pv.title or "", pv.company or "", pv.salary or "",
                     pv.location or "", (pv.description or "")[:500]))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


async def get_vacancy(s, vacancy_id: int) -> Vacancy | None:
    return await s.get(Vacancy, vacancy_id)


async def vacancy_exists(s, external_id: str) -> bool:
    """external_id уже видели: живая вакансия или надгробие от TTL-удаления."""
    if await s.scalar(select(Vacancy.id).where(Vacancy.external_id == external_id)):
        return True
    return await s.get(SeenExternalId, external_id) is not None


async def pending_unpushed(s, limit: int = 10) -> list[Vacancy]:
    q = (
        select(Vacancy)
        .where(Vacancy.status == "pending", Vacancy.pushed_at.is_(None))
        .order_by(Vacancy.created_at)
        .limit(limit)
    )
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


async def mark_pushed(s, vacancy_ids: list[int]) -> None:
    if not vacancy_ids:
        return
    await s.execute(
        update(Vacancy).where(Vacancy.id.in_(vacancy_ids))
        .values(pushed_at=utcnow()))


async def decide_vacancy(s, vacancy_id: int, approved: bool, admin_id: int,
                         note: str = "") -> Vacancy | None:
    v = await s.get(Vacancy, vacancy_id)
    if v is None or v.status != "pending":
        return None
    v.status = "approved" if approved else "rejected"
    v.approved_at = utcnow() if approved else None
    v.decided_by = admin_id
    v.rejection_note = note[:250]
    await s.flush()
    return v


async def week_vacancies(s, cand: CandidateProfile, *, limit: int,
                         offset: int = 0, exclude_ids: set[int] | None = None,
                         ) -> tuple[list[Vacancy], int]:
    """Вакансии за неделю под профиль кандидата (+сколько всего).

    Окно — по approved_at (P0-5): вакансия из канала могла быть опубликована
    неделю назад, а одобрена модератором только вчера — она должна попасть
    в ленту (TTL всё равно отсчитывается от posted_at).
    """
    since = utcnow() - timedelta(days=7)
    q = (
        select(Vacancy)
        .where(Vacancy.status == "approved", Vacancy.approved_at >= since)
        .order_by(Vacancy.approved_at.desc())
    )
    rows = await s.scalars(q)
    excl = exclude_ids or set()
    matched = [v for v in rows if v.id not in excl and candidate_matches(cand, v)]
    total = len(matched)
    return matched[offset:offset + limit], total


async def digest_vacancies(s, cand: CandidateProfile, since: datetime,
                           limit: int, offset: int = 0,
                           ) -> tuple[list[Vacancy], int]:
    """Дайджест: одобренные с момента since, подходящие, ЕЩЁ НЕ ОТПРАВЛЕННЫЕ.

    P0-5: фильтр по approved_at (не posted_at — ручная модерация откладывает
    дату); уже отправленное исключается в SQL (NOT EXISTS) ДО LIMIT — раньше
    лимит съедался отправленными и дайджест терял вакансии молча.
    Возвращает (страница, всего подходящих).
    """
    sent_exists = (
        select(SentVacancy.vacancy_id)
        .where(SentVacancy.user_id == cand.user_id,
               SentVacancy.vacancy_id == Vacancy.id)
        .exists()
    )
    q = (
        select(Vacancy)
        .where(Vacancy.status == "approved", Vacancy.approved_at >= since,
               ~sent_exists)
        .order_by(Vacancy.approved_at.desc())
    )
    rows = await s.scalars(q)
    matched = [v for v in rows if candidate_matches(cand, v)]
    return matched[offset:offset + limit], len(matched)


async def delete_expired_vacancies(s, ttl_days: int,
                                   tombstone_days: int = 90) -> int:
    """Вакансии старше ttl_days (любого статуса) + их лайки/репорты/доставка.

    Перед удалением external_id фиксируем в seen_external_ids (надгробие):
    вакансия, всё ещё висящая в каталоге источника, не должна вернуться.
    Заодно чистим надгробия старше tombstone_days. Возвращает число
    удалённых вакансий.
    """
    border = utcnow() - timedelta(days=ttl_days)
    rows = (await s.execute(
        select(Vacancy.id, Vacancy.external_id).where(Vacancy.posted_at < border))).all()
    if rows:
        for _, external_id in rows:
            if await s.get(SeenExternalId, external_id) is None:
                s.add(SeenExternalId(external_id=external_id))
        await s.flush()
        ids = [vid for vid, _ in rows]
        await s.execute(delete(SentVacancy).where(SentVacancy.vacancy_id.in_(ids)))
        await s.execute(delete(VacancyLike).where(VacancyLike.vacancy_id.in_(ids)))
        await s.execute(delete(VacancyReport).where(VacancyReport.vacancy_id.in_(ids)))
        await s.execute(delete(Vacancy).where(Vacancy.id.in_(ids)))
    # надгробия старше tombstone_days: источник давно обновился, можно забыть
    ts_border = utcnow() - timedelta(days=tombstone_days)
    await s.execute(delete(SeenExternalId).where(SeenExternalId.seen_at < ts_border))
    return len(rows)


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


async def unresolved_vacancy_reporters(s, vacancy_id: int) -> int:
    """Сколько разных пользователей оставили нерешённые репорты."""
    return int(await s.scalar(
        select(func.count(func.distinct(VacancyReport.user_id))).where(
            VacancyReport.vacancy_id == vacancy_id,
            VacancyReport.resolved.is_(False))) or 0)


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
    """Избранные кандидаты рекрутера (свежие первыми)."""
    q = (
        select(CandidateProfile)
        .join(ResumeLike, ResumeLike.candidate_id == CandidateProfile.user_id)
        .where(ResumeLike.recruiter_id == recruiter_id)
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


async def add_sent(s, user_id: int, vacancy_id: int, via: str = "instant") -> None:
    s.add(SentVacancy(user_id=user_id, vacancy_id=vacancy_id, via=via))
    await s.flush()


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


# ---------------------------------------------------------------- каналы


async def list_channels(s, *, enabled: bool | None = None) -> list[Channel]:
    q = select(Channel).order_by(Channel.name)
    if enabled is not None:
        q = q.where(Channel.enabled.is_(enabled))
    return list(await s.scalars(q))


async def add_channel(s, name: str, added_by: int | None = None) -> Channel | None:
    name = name.strip().lstrip("@").split("/")[-1]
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
    name = name.strip().lstrip("@")
    res = await s.execute(delete(Channel).where(Channel.name == name))
    return bool(res.rowcount)


async def set_channel_cursor(s, name: str, last_post_id: int) -> None:
    await s.execute(
        update(Channel).where(Channel.name == name).values(last_post_id=last_post_id))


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


# ---------------------------------------------------------------- статистика


async def admin_stats(s) -> dict:
    async def _count(model, *conds):
        q = select(func.count()).select_from(model)
        for c in conds:
            q = q.where(c)
        return int(await s.scalar(q) or 0)

    return {
        "users": await _count(User, User.blocked.is_(False)),
        "candidates": await _count(CandidateProfile, CandidateProfile.active.is_(True)),
        "candidates_off": await _count(CandidateProfile, CandidateProfile.active.is_(False)),
        "recruiters": await _count(RecruiterProfile, RecruiterProfile.active.is_(True)),
        "recruiters_off": await _count(RecruiterProfile, RecruiterProfile.active.is_(False)),
        "vac_pending": await _count(Vacancy, Vacancy.status == "pending"),
        "vac_approved": await _count(Vacancy, Vacancy.status == "approved"),
        "vac_rejected": await _count(Vacancy, Vacancy.status == "rejected"),
        "vac_likes": await _count(VacancyLike),
        "resume_likes": await _count(ResumeLike),
        "reports": await _count(VacancyReport, VacancyReport.resolved.is_(False))
        + await _count(ResumeReport, ResumeReport.resolved.is_(False)),
        "channels": await _count(Channel, Channel.enabled.is_(True)),
    }
