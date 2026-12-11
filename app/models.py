"""ORM-модели OpenToWork (SQLAlchemy 2.0, asyncio; PostgreSQL / SQLite).

Схема спроектирована переносимой между диалектами: автоинкрементные PK —
BigInteger с вариантом Integer для SQLite (иначе там не работает
autoincrement), списки — JSON, байты медиа — LargeBinary (blob).
"""
from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    JSON, BigInteger, Boolean, DateTime, ForeignKey, Index, Integer,
    LargeBinary, String, Text, func,
)
from sqlalchemy.orm import (
    DeclarativeBase, Mapped, mapped_column, relationship,
)

# SQLite: автоинкремент работает только у INTEGER PRIMARY KEY
BigIntPK = BigInteger().with_variant(Integer, "sqlite")


def utcnow() -> datetime:
    """Наивный UTC — единый способ хранения времени во всём проекте."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------- пользователи

class User(Base):
    """Телеграм-пользователь: кандидат, рекрутер или оба (у админа — всегда оба)."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # tg user id
    username: Mapped[str] = mapped_column(String(64), default="")
    first_name: Mapped[str] = mapped_column(String(128), default="")
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # кулдаун верификации: до этого момента новые примеры не выдаются
    verify_locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # blocked — бот недоступен (Forbidden при рассылке); снимается при любом
    # входящем апдейте / my_chat_member (P0-4). banned — настоящий бан админом.
    blocked: Mapped[bool] = mapped_column(Boolean, default=False)
    banned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, server_default=func.now())
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    candidate: Mapped["CandidateProfile"] = relationship(back_populates="user", cascade="all, delete-orphan")
    recruiter: Mapped["RecruiterProfile"] = relationship(back_populates="user", cascade="all, delete-orphan")


class CandidateProfile(Base):
    """Профиль кандидата: без него вакансии не показываем."""

    __tablename__ = "candidate_profiles"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    title: Mapped[str] = mapped_column(String(128), default="")   # «должность»
    about: Mapped[str] = mapped_column(Text, default="")
    country: Mapped[str] = mapped_column(String(64), default="")
    links: Mapped[str] = mapped_column(String(512), default="")   # сайт/LinkedIn
    contact: Mapped[str] = mapped_column(String(128), default="")  # @username для связи
    # медиа: байты в БД (решение владельца) + кэш file_id после первой отправки.
    # deferred: до CV_MAX_MB (v1.8 T9, по умолчанию 5 МБ) — подгружаются явно
    # там, где нужны (карточка/CV), иначе поиск на сотню анкет тянул все CV
    # в память
    photo_blob: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True, deferred=True)
    photo_file_id: Mapped[str] = mapped_column(String(128), default="")
    video_file_id: Mapped[str] = mapped_column(String(128), default="")
    cv_blob: Mapped[bytes | None] = mapped_column(
        LargeBinary, nullable=True, deferred=True)
    cv_file_id: Mapped[str] = mapped_column(String(128), default="")
    cv_file_name: Mapped[str] = mapped_column(String(256), default="")
    roles: Mapped[list] = mapped_column(JSON, default=list)    # слаги ролей
    levels: Mapped[list] = mapped_column(JSON, default=list)   # intern/junior/...
    frequency: Mapped[str] = mapped_column(String(16), default="instant")  # instant/daily/weekly
    want_all: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)  # деактивация профиля
    # видимость рекрутерам — ОТДЕЛЬНО от active (v1.2): candidate может
    # скрыть анкету от поиска/лайков/CV, но продолжать получать вакансии.
    # instant/digest/week фильтруют по active, поиск/избранное/CV — по searchable.
    searchable: Mapped[bool] = mapped_column(Boolean, default=True)
    # T5: момент согласия на обработку данных (PII) — ставится на первом
    # шаге визарда, до ввода любых персональных данных. NULL — анкета
    # создана до появления согласия либо согласие не дано
    consent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # v1.4: фильтры подбора — формат работы (слаги remote/hybrid/onsite,
    # пустой список = любой) и «только вакансии с указанной зарплатой».
    # Проверяются в match_candidate ДО want_all — это явный выбор пользователя
    work_formats: Mapped[list] = mapped_column(JSON, default=list)
    only_with_salary: Mapped[bool] = mapped_column(Boolean, default=False)
    # v2.2 T7: гео-фильтр подбора. country_code — ISO-2 страны анкеты
    # (geo.country_code(country), бэкфилл для старых строк); geo_mode —
    # any (вакансии любых стран) | country_remote (своя страна + удалёнка)
    country_code: Mapped[str] = mapped_column(String(8), default="")
    geo_mode: Mapped[str] = mapped_column(String(16), default="any")
    last_digest_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    user: Mapped[User] = relationship(back_populates="candidate")


class RecruiterProfile(Base):
    """Профиль рекрутера: компания + контакт для кандидатов."""

    __tablename__ = "recruiter_profiles"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    company: Mapped[str] = mapped_column(String(128), default="")
    about: Mapped[str] = mapped_column(Text, default="")
    contact: Mapped[str] = mapped_column(String(128), default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    user: Mapped[User] = relationship(back_populates="recruiter")


# ---------------------------------------------------------------- вакансии

class Vacancy(Base):
    """Вакансия: спарсенная (канал/hirify) или от рекрутера.

    Жизненный цикл: pending (ждёт модерации в предложке) → approved (в общем
    пуле, уходит кандидатам) / rejected. posted_at — дата публикации в
    источнике; по ней работает TTL 3 недели и окно «вакансии за неделю».
    """

    __tablename__ = "vacancies"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(64))            # channel:<name> | hirify | recruiter
    external_id: Mapped[str] = mapped_column(String(128), unique=True)  # дедуп источника
    author_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # рекрутер
    title: Mapped[str] = mapped_column(String(256), default="")
    company: Mapped[str] = mapped_column(String(128), default="")
    salary: Mapped[str] = mapped_column(String(128), default="")
    work_format: Mapped[str] = mapped_column(String(64), default="")
    employment: Mapped[str] = mapped_column(String(64), default="")
    grade: Mapped[str] = mapped_column(String(32), default="")
    location: Mapped[str] = mapped_column(String(128), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    skills: Mapped[list] = mapped_column(JSON, default=list)
    # основной контакт рекрутера (flattened TGContact)
    contact_kind: Mapped[str] = mapped_column(String(16), default="")   # username|user_id|channel
    contact_value: Mapped[str] = mapped_column(String(128), default="")
    contact_display: Mapped[str] = mapped_column(String(128), default="")
    contact_url: Mapped[str] = mapped_column(String(256), default="")
    extra_contacts: Mapped[list] = mapped_column(JSON, default=list)
    url: Mapped[str] = mapped_column(String(512), default="")  # страница источника
    # отпечаток содержимого для кросс-источниковой дедупликации
    fingerprint: Mapped[str] = mapped_column(String(128), default="")
    # ключ «один рекрутер — одна вакансия» (title+company+контакт); без
    # личного контакта (kind username/user_id) — пустая строка
    dedup_key: Mapped[str] = mapped_column(String(64), default="")
    roles: Mapped[list] = mapped_column(JSON, default=list)     # слаги (теггинг при вставке)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    posted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # ушло в предложку
    decided_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rejection_note: Mapped[str] = mapped_column(String(256), default="")
    # сколько раз рекрутер продлевал вакансию (C1, максимум VACANCY_MAX_EXTENSIONS)
    extensions: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0", default=0)

    __table_args__ = (
        Index("ix_vacancies_status_posted", "status", "posted_at"),
        Index("ix_vacancies_status_approved", "status", "approved_at"),
        Index("ix_vacancies_fingerprint", "fingerprint"),
        Index("ix_vacancies_dedup_key", "dedup_key"),
        # v2.1 T5: TTL-уборка фильтрует по одному posted_at — составной
        # (status, posted_at) ей не подходит; запросы рекрутера идут по
        # author_user_id без индекса
        Index("ix_vacancies_posted_at", "posted_at"),
        Index("ix_vacancies_author_status", "author_user_id", "status"),
    )


class VacancyLike(Base):
    """Лайк вакансии: виден всем (счётчик на кнопке карточки)."""

    __tablename__ = "vacancy_likes"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_vacancy_likes_vacancy", "vacancy_id"),
    )


class VacancyApplication(Base):
    """Отклик кандидата на вакансию рекрутера (v1.4).

    Только для вакансий с author_user_id (у канальных/hirify контакт
    внешний, кнопки «Откликнуться» у них нет). Уникальность пары
    (user_id, vacancy_id) — на составном PK: повторный отклик отбивается
    IntegrityError ещё до отправки, а гонка двух тапов — на уровне БД.

    v1.8 T6: статус отклика (new|viewed|invited|declined) и момент
    решения — рекрутер видит отклики в «Моих вакансиях» и решает по ним
    кнопками прямо из уведомления."""

    __tablename__ = "vacancy_applications"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # v1.8 T6: статус; decided_at заполняется только для invited/declined
    status: Mapped[str] = mapped_column(String(16), default="new")
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        Index("ix_vacancy_applications_vacancy", "vacancy_id"),
    )


class VacancyReport(Base):
    """Репорт вакансии: причина прилетает админу в предложку."""

    __tablename__ = "vacancy_reports"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"))
    reason: Mapped[str] = mapped_column(String(256), default="")
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_vacancy_reports_vac", "vacancy_id"),
        Index("ix_vacancy_reports_user_vac", "user_id", "vacancy_id"),
    )


class ResumeLike(Base):
    """Лайк рекрутера на карточку кандидата = избранное + уведомление кандидату."""

    __tablename__ = "resume_likes"

    recruiter_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    candidate_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_resume_likes_candidate", "candidate_id"),
    )


class ResumeReport(Base):
    """Репорт на профиль кандидата."""

    __tablename__ = "resume_reports"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    reporter_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    candidate_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    reason: Mapped[str] = mapped_column(String(256), default="")
    resolved: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SentVacancy(Base):
    """Что уже доставлено кандидату — дедуп instant/дайджестов/ленты."""

    __tablename__ = "sent_vacancies"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    vacancy_id: Mapped[int] = mapped_column(ForeignKey("vacancies.id"), primary_key=True)
    via: Mapped[str] = mapped_column(String(16), default="instant")
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        Index("ix_sent_vacancies_vacancy", "vacancy_id"),
        # v2.1 T5: instant_day_counts ходит по (user_id, sent_at) —
        # дневные счётчики на каждом тике мгновенной доставки
        Index("ix_sent_vacancies_user_sent", "user_id", "sent_at"),
    )


# ---------------------------------------------------------------- инфраструктура

class KV(Base):
    """Ключ-значение: состояние планировщика в БД (P0-5).

    Раньше «последний день дайджеста» жил в памяти — после рестарта дайджест
    уходил повторно, а пропущенное из-за простоя время терялось.
    """

    __tablename__ = "kv"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    # v1.8 T5: 512 — в пульс worker_last_stats добавлены причины пропуска
    # постов (reasons), JSON перестал помещаться в 128 символов
    value: Mapped[str] = mapped_column(String(512), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Channel(Base):
    """ТГ-канал-источник парсинга (управляется админом на лету)."""

    __tablename__ = "channels"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)   # username без @
    title: Mapped[str] = mapped_column(String(128), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_post_id: Mapped[int] = mapped_column(BigInteger, default=0)
    # доверенный канал: вакансии с ролями одобряются без модерации (C4)
    auto_approve: Mapped[bool] = mapped_column(Boolean, default=False)
    # здоровье канала (E2): счётчик неудач подряд, последний успех/ошибка;
    # при fail_count ≥ 96 (≈ сутки при интервале 15 мин) воркер выключает канал
    fail_count: Mapped[int] = mapped_column(Integer, default=0)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str] = mapped_column(String(256), default="")
    added_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SeenExternalId(Base):
    """Надгробие external_id: вакансию удалили по TTL, но из каталога
    источника она всё ещё прилетает — не вставляем повторно.

    Записи старше TOMBSTONE_DAYS вычищаются (за это время источник
    обновляется и карточка уходит из каталога).
    """

    __tablename__ = "seen_external_ids"

    external_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FsmRecord(Base):
    """Состояние FSM в БД: незавершённые анкеты переживают рестарт/деплой.

    Раньше MemoryStorage терял всё при каждом деплое Railway. Данные — JSON
    (ensure_ascii=False), поэтому в FSM нельзя класть байты: у визарда в
    FSM лежат только file_id медиа (байты скачиваются перед записью в БД).
    """

    __tablename__ = "fsm_records"

    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    state: Mapped[str | None] = mapped_column(String(128), nullable=True)
    data: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)

    # v2.1 T5: delete_stale_fsm фильтрует по updated_at без индекса
    __table_args__ = (
        Index("ix_fsm_records_updated_at", "updated_at"),
    )


class SavedSearch(Base):
    """v2.2 T8: подписка пользователя на поисковый запрос (/find).

    query — нормализованный: слова из _find_words в нижнем регистре
    через пробел (до 5 слов, до 128 символов). Новые совпадения приходят
    в цикле мгновенной доставки (via='search'). Уникальность пары
    (user_id, query) — дубликаты подписок отбиваются на уровне БД."""

    __tablename__ = "saved_searches"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True,
                                    autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    query: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    __table_args__ = (
        Index("uq_saved_searches_user_query", "user_id", "query", unique=True),
    )


class Broadcast(Base):
    """Массовая рассылка админа: журнал + прогресс."""

    __tablename__ = "broadcasts"

    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    admin_id: Mapped[int] = mapped_column(BigInteger)
    text: Mapped[str] = mapped_column(Text, default="")
    target: Mapped[str] = mapped_column(String(16), default="all")  # all/candidates/recruiters
    status: Mapped[str] = mapped_column(String(16), default="running")
    total: Mapped[int] = mapped_column(default=0)
    sent: Mapped[int] = mapped_column(default=0)
    failed: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
