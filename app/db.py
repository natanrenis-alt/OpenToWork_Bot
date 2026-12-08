"""Движок БД и сессии (SQLAlchemy 2.0 async): PostgreSQL в проде, SQLite локально.

create_all + сиды каналов выполняются при старте каждого сервиса (бот и
воркер) — идемпотентно, миграции для v1 не нужны (схема создаётся с нуля;
добавление новых колонок к существующим таблицам — точечные ALTER ниже).
"""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine,
)

from .config import SEED_CHANNELS
from .models import Base, Channel

log = logging.getLogger("otw.db")


def normalize_db_url(url: str) -> str:
    """Привести DATABASE_URL к диалекту asyncpg — единственное место правки.

    Railway отдаёт `postgres://` или `postgresql://`, а create_async_engine
    требует `postgresql+asyncpg://` (иначе NoSuchModuleError /
    ModuleNotFoundError: psycopg). Заодно переносим sslmode из query в
    понятный asyncpg параметр ssl (sslmode asyncpg не принимает вовсе).
    """
    for old in ("postgres://", "postgresql://"):
        if url.startswith(old):
            url = "postgresql+asyncpg://" + url[len(old):]
            break
    if not url.startswith("postgresql+asyncpg://"):
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    query: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "sslmode":
            # asyncpg: ssl=False / "require"; verify-* не поддерживаем —
            # требуем шифрование без проверки CA (Railway-прокси достаточно)
            if value != "disable":
                query.append(("ssl", "require"))
        else:
            query.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


def _sqlite_savepoint_fix(engine: AsyncEngine) -> AsyncEngine:
    """Официальный рецепт SQLAlchemy для pysqlite/aiosqlite: без него
    SAVEPOINT не работает — RELEASE внешнего savepoint молча КОММИТИТ
    транзакцию (B1: бронь instant-доставки тогда не откатывается при
    неудачной отправке). Отключаем имплицитные транзакции драйвера и
    выдаём BEGIN сами."""
    from sqlalchemy import event

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_autocommit(dbapi_connection, connection_record):  # noqa: ANN001
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _sqlite_begin(conn):  # noqa: ANN001
        conn.exec_driver_sql("BEGIN")

    return engine


def make_engine(database_url: str) -> AsyncEngine:
    """Engine по URL. SQLite-путь автоматически получает каталог data/."""
    database_url = normalize_db_url(database_url)
    if database_url.startswith("sqlite"):
        # sqlite+aiosqlite:///./data/opentowork.db → ./data
        path = database_url.split("///", 1)[-1]
        if path and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_async_engine(database_url, echo=False)
        return _sqlite_savepoint_fix(engine)
    # PostgreSQL (Railway): пул щадящий, сервис один на процесс
    return create_async_engine(database_url, echo=False, pool_pre_ping=True, pool_size=5, max_overflow=5)


# Бот и воркер стартуют одновременно: в PostgreSQL инициализацию схемы
# сериализуем advisory-блокировкой (второй процесс просто подождёт).
_ADVISORY_LOCK_KEY = 727001

# Точечные миграции для уже существующих баз: create_all не расширяет
# готовые таблицы. PostgreSQL поддерживает IF NOT EXISTS у всего; SQLite —
# только у CREATE INDEX, поэтому ALTER там идут через «пробуем, ошибку
# игнорируем» (savepoint ниже).
_MIGRATIONS_PG = (
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS banned BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS verify_locked_until TIMESTAMP",
    "ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS fingerprint VARCHAR(128) NOT NULL DEFAULT ''",
    "ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS dedup_key VARCHAR(64) NOT NULL DEFAULT ''",
    "ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS extensions INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE channels ADD COLUMN IF NOT EXISTS auto_approve BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE channels ADD COLUMN IF NOT EXISTS fail_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE channels ADD COLUMN IF NOT EXISTS last_ok_at TIMESTAMP",
    "ALTER TABLE channels ADD COLUMN IF NOT EXISTS last_error VARCHAR(256) NOT NULL DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_status_approved ON vacancies (status, approved_at)",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_fingerprint ON vacancies (fingerprint)",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_dedup_key ON vacancies (dedup_key)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_reports_vac ON vacancy_reports (vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_reports_user_vac ON vacancy_reports (user_id, vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_likes_vacancy ON vacancy_likes (vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_resume_likes_candidate ON resume_likes (candidate_id)",
    "CREATE INDEX IF NOT EXISTS ix_sent_vacancies_vacancy ON sent_vacancies (vacancy_id)",
)
_MIGRATIONS_SQLITE = (
    "ALTER TABLE users ADD COLUMN banned BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE users ADD COLUMN verify_locked_until TIMESTAMP",
    "ALTER TABLE vacancies ADD COLUMN fingerprint VARCHAR(128) NOT NULL DEFAULT ''",
    "ALTER TABLE vacancies ADD COLUMN dedup_key VARCHAR(64) NOT NULL DEFAULT ''",
    "ALTER TABLE vacancies ADD COLUMN extensions INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE channels ADD COLUMN auto_approve BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE channels ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE channels ADD COLUMN last_ok_at TIMESTAMP",
    "ALTER TABLE channels ADD COLUMN last_error VARCHAR(256) NOT NULL DEFAULT ''",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_status_approved ON vacancies (status, approved_at)",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_fingerprint ON vacancies (fingerprint)",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_dedup_key ON vacancies (dedup_key)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_reports_vac ON vacancy_reports (vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_reports_user_vac ON vacancy_reports (user_id, vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_likes_vacancy ON vacancy_likes (vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_resume_likes_candidate ON resume_likes (candidate_id)",
    "CREATE INDEX IF NOT EXISTS ix_sent_vacancies_vacancy ON sent_vacancies (vacancy_id)",
)


async def init_db(engine: AsyncEngine) -> None:
    """Создать схему и засеять стартовые каналы (идемпотентно)."""
    is_pg = engine.dialect.name == "postgresql"
    async with engine.begin() as conn:
        if is_pg:
            await conn.execute(
                text(f"SELECT pg_advisory_lock({_ADVISORY_LOCK_KEY})"))
        try:
            await conn.run_sync(Base.metadata.create_all)
            migrations = _MIGRATIONS_PG if is_pg else _MIGRATIONS_SQLITE
            for stmt in migrations:
                try:
                    async with conn.begin_nested():
                        await conn.execute(text(stmt))
                except Exception:  # noqa: BLE001 — колонка/индекс уже есть
                    log.debug("Миграция пропущена: %s", stmt)
        finally:
            if is_pg:
                await conn.execute(
                    text(f"SELECT pg_advisory_unlock({_ADVISORY_LOCK_KEY})"))
    await backfill_dedup_keys(engine)
    # сиды каналов — только если таблица пуста (админ мог всё удалить намеренно)
    from sqlalchemy import func, select
    async with AsyncSession(engine) as s:
        count = await s.scalar(select(func.count()).select_from(Channel))
        if not count:
            s.add_all([Channel(name=name) for name in SEED_CHANNELS])
            await s.commit()
            log.info("Seed: добавлено %d стартовых каналов парсинга", len(SEED_CHANNELS))


async def backfill_dedup_keys(engine: AsyncEngine,
                              batch: int = 500) -> int:
    """Одноразовый бэкфилл ключей дедупа для старых строк (schema v1).

    Строки с dedup_key='' и непустым contact_value получают пересчитанные
    fingerprint и dedup_key (пачками по 500, чтобы не держать всю таблицу
    в памяти). Идемпотентно: строк с уже заполненным ключом не касается.
    Возвращает число обновлённых строк.
    """
    from sqlalchemy import update

    from .models import Vacancy
    from .repo import compute_dedup_keys
    updated = 0
    async with AsyncSession(engine) as s:
        last_id = 0
        while True:
            rows = (await s.execute(
                select(Vacancy.id, Vacancy.title, Vacancy.company,
                       Vacancy.description, Vacancy.contact_kind,
                       Vacancy.contact_value)
                .where(Vacancy.id > last_id,
                       Vacancy.dedup_key == "",
                       Vacancy.contact_value != "")
                .order_by(Vacancy.id).limit(batch))).all()
            if not rows:
                break
            last_id = rows[-1].id
            for row in rows:
                fp, dk = compute_dedup_keys(
                    row.title, row.company, row.description,
                    row.contact_value if row.contact_kind in ("username", "user_id")
                    else "")
                await s.execute(
                    update(Vacancy).where(Vacancy.id == row.id)
                    .values(fingerprint=fp, dedup_key=dk))
                updated += 1
            await s.commit()
    if updated:
        log.info("Бэкфилл ключей дедупа: обновлено %d вакансий", updated)
    return updated


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)
