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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine,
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


def make_engine(database_url: str, *, pool_size: int = 10,
                max_overflow: int = 20) -> AsyncEngine:
    """Engine по URL. SQLite-путь автоматически получает каталог data/.

    D1: для PostgreSQL пул стал шире (DB_POOL_SIZE/DB_MAX_OVERFLOW,
    timeout 30 c, recycle 30 мин) — сессия живёт всё время хендлера, а
    хендлеры ленты/поиска отправляют карточки с паузами: старых 5+5 не
    хватало при 15+ одновременных пользователях. Для SQLite пул не
    настраиваем (одно соединение на файл)."""
    database_url = normalize_db_url(database_url)
    if database_url.startswith("sqlite"):
        # sqlite+aiosqlite:///./data/opentowork.db → ./data
        path = database_url.split("///", 1)[-1]
        if path and path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        engine = create_async_engine(database_url, echo=False)
        return _sqlite_savepoint_fix(engine)
    # PostgreSQL (Railway)
    return create_async_engine(
        database_url, echo=False, pool_pre_ping=True,
        pool_size=pool_size, max_overflow=max_overflow,
        pool_timeout=30, pool_recycle=1800)


# Бот и воркер стартуют одновременно: в PostgreSQL ВСЯ инициализация (схема,
# миграции, бэкфиллы, сиды каналов) сериализуется advisory-блокировкой на
# отдельном соединении — второй процесс просто подождёт. v1.5: раньше лок
# покрывал только create_all, а сиды и бэкфиллы бежали вне его — на пустой
# БД оба процесса вставляли одни и те же 20 каналов, и один падал на
# IntegrityError по channels.name (то же — с KV-маркером бэкфилла).
_ADVISORY_LOCK_KEY = 727001

# Точечные миграции для уже существующих баз: create_all не расширяет
# готовые таблицы. D2: колонки описаны кортежами (таблица, колонка,
# DDL-тип с DEFAULT) и добавляются через _ensure_column — по inspect, без
# «пробуем и глотаем любую ошибку»: реальная проблема миграции теперь
# видна в логе и роняет старт, а не прячется.
_MIGRATION_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("users", "banned", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("users", "verify_locked_until", "TIMESTAMP"),
    ("vacancies", "fingerprint", "VARCHAR(128) NOT NULL DEFAULT ''"),
    ("vacancies", "dedup_key", "VARCHAR(64) NOT NULL DEFAULT ''"),
    ("vacancies", "extensions", "INTEGER NOT NULL DEFAULT 0"),
    ("channels", "auto_approve", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("channels", "fail_count", "INTEGER NOT NULL DEFAULT 0"),
    ("channels", "last_ok_at", "TIMESTAMP"),
    ("channels", "last_error", "VARCHAR(256) NOT NULL DEFAULT ''"),
    # v1.2: видимость рекрутерам отдельно от участия в подборе. Для свежих
    # строк DEFAULT TRUE; старым строкам с active=0 ниже ставится
    # searchable=0 (одноразовый бэкфилл), чтобы скрытые анкеты не всплыли
    ("candidate_profiles", "searchable", "BOOLEAN NOT NULL DEFAULT TRUE"),
    # v1.3 (T5): момент согласия на обработку данных. Бэкфилл НЕ делаем:
    # согласие не фиктивное — старым анкетам его не приписываем
    ("candidate_profiles", "consent_at", "TIMESTAMP"),
    # v1.4: фильтры подбора — формат работы и «только с зарплатой»
    ("candidate_profiles", "work_formats", "JSON NOT NULL DEFAULT '[]'"),
    ("candidate_profiles", "only_with_salary", "BOOLEAN NOT NULL DEFAULT FALSE"),
    # v2.2 T7: гео-фильтр подбора — код страны анкеты и режим
    # (any | country_remote); бэкфилл кодов — backfill_country_codes
    ("candidate_profiles", "country_code", "VARCHAR(8) NOT NULL DEFAULT ''"),
    ("candidate_profiles", "geo_mode", "VARCHAR(16) NOT NULL DEFAULT 'any'"),
    # v1.8 T6: статусы откликов — рекрутер решает по отклику кнопками
    # (new|viewed|invited|declined); decided_at — момент решения
    ("vacancy_applications", "status", "VARCHAR(16) NOT NULL DEFAULT 'new'"),
    ("vacancy_applications", "decided_at", "TIMESTAMP"),
)
# Индексы: CREATE INDEX IF NOT EXISTS поддерживается обоими диалектами
_MIGRATION_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS ix_vacancies_status_approved ON vacancies (status, approved_at)",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_fingerprint ON vacancies (fingerprint)",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_dedup_key ON vacancies (dedup_key)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_reports_vac ON vacancy_reports (vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_reports_user_vac ON vacancy_reports (user_id, vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_vacancy_likes_vacancy ON vacancy_likes (vacancy_id)",
    "CREATE INDEX IF NOT EXISTS ix_resume_likes_candidate ON resume_likes (candidate_id)",
    "CREATE INDEX IF NOT EXISTS ix_sent_vacancies_vacancy ON sent_vacancies (vacancy_id)",
    # v2.1 T5: индексы под горячие запросы (дублируют Index в __table_args__
    # моделей — для баз, созданных до v2.1, create_all их не добавит):
    # delete_expired_vacancies (posted_at), запросы рекрутера
    # (author_user_id, status), delete_stale_fsm (updated_at),
    # instant_day_counts (user_id, sent_at)
    "CREATE INDEX IF NOT EXISTS ix_vacancies_posted_at ON vacancies (posted_at)",
    "CREATE INDEX IF NOT EXISTS ix_vacancies_author_status ON vacancies (author_user_id, status)",
    "CREATE INDEX IF NOT EXISTS ix_fsm_records_updated_at ON fsm_records (updated_at)",
    "CREATE INDEX IF NOT EXISTS ix_sent_vacancies_user_sent ON sent_vacancies (user_id, sent_at)",
)

# v1.9 T4: поиск по подстроке (repo.search_vacancies / _search_ids_stmt)
# ходит через lower(col) LIKE '%слово%' — на PostgreSQL это полный скан
# таблицы. GIN-индексы pg_trgm по выражению lower(col) закрывают те же
# запросы без их переписывания. Только PostgreSQL; каждый CREATE — в
# savepoint с мягкой ошибкой (нет прав/расширения — предупреждение,
# но не падение старта).
_TRGM_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("ix_vacancies_title_trgm", "vacancies", "title"),
    ("ix_vacancies_company_trgm", "vacancies", "company"),
    ("ix_vacancies_description_trgm", "vacancies", "description"),
    ("ix_candidate_profiles_title_trgm", "candidate_profiles", "title"),
    ("ix_candidate_profiles_about_trgm", "candidate_profiles", "about"),
)


def _ensure_column(conn, table: str, column: str, ddl: str) -> bool:
    """ALTER TABLE … ADD COLUMN, только если колонки нет (по inspect).

    Возвращает True, если колонка добавлена. Прочие исключения (нет
    таблицы, нет прав и т.п.) пробрасываются наверх после log.exception —
    ошибки миграций не глотаются (D2).
    """
    from sqlalchemy import inspect

    existing = {c["name"] for c in inspect(conn).get_columns(table)}
    if column in existing:
        return False
    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    return True


def _widen_column(conn, table: str, column: str, ddl_type: str,
                  marker: str) -> bool:
    """v1.8 T5: безопасное расширение ТИПА колонки (kv.value 128→512).

    Новый ALTER для уже существующей колонки: PostgreSQL расширяет
    varchar метаданными (без rewrite) — выполняем, если тип ещё старый;
    SQLite длину varchar не enforcing и ALTER COLUMN не поддерживает —
    там делать нечего, пропускаем молча. В отличие от _ensure_column,
    ошибки НЕ роняют старт: расширение косметическое для старых баз,
    свежие создаются сразу с новым типом из модели.
    """
    from sqlalchemy import inspect

    try:
        if conn.dialect.name != "postgresql":
            return False
        col = next((c for c in inspect(conn).get_columns(table)
                    if c["name"] == column), None)
        if col is None or marker in str(col.get("type", "")):
            return False
        conn.execute(text(
            f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {ddl_type}"))
        return True
    except Exception:  # noqa: BLE001 — расширение типа не критично
        log.info("Тип %s.%s не расширен до %s — не блокируем старт",
                 table, column, ddl_type)
        return False


def _run_migrations(conn) -> int:
    """Колонки + индексы в одной транзакции инициализации. Возвращает
    число добавленных колонок."""
    added = 0
    for table, column, ddl in _MIGRATION_COLUMNS:
        try:
            if _ensure_column(conn, table, column, ddl):
                added += 1
        except Exception:
            log.exception("Миграция колонки %s.%s провалилась", table, column)
            raise
    for stmt in _MIGRATION_INDEXES:
        try:
            conn.execute(text(stmt))
        except Exception:
            log.exception("Миграция индекса провалилась: %s", stmt)
            raise
    # v1.8 T5: kv.value String(128) → String(512) — пульс воркера с
    # причинами пропусков (reasons) не помещается в 128 символов
    _widen_column(conn, "kv", "value", "VARCHAR(512)", "512")
    # v1.9 T4: trigram-индексы для LIKE-поиска — только PostgreSQL.
    # Каждый шаг в собственном savepoint: без него упавший DDL
    # абортит всю транзакцию инициализации на PG. Ошибки мягкие —
    # отсутствие расширения/прав не должно блокировать старт сервиса.
    if conn.dialect.name == "postgresql":
        try:
            with conn.begin_nested():
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        except Exception as e:  # noqa: BLE001 — старт не блокируем
            log.warning("Расширение pg_trgm не создано: %s", e)
        for name, table, col in _TRGM_INDEXES:
            try:
                with conn.begin_nested():
                    conn.execute(text(
                        f"CREATE INDEX IF NOT EXISTS {name} ON {table} "
                        f"USING gin (lower({col}) gin_trgm_ops)"))
            except Exception as e:  # noqa: BLE001 — старт не блокируем
                log.warning("Индекс %s не создан: %s", name, e)
    return added


async def init_db(engine: AsyncEngine) -> None:
    """Создать схему и засеять стартовые каналы (идемпотентно).

    v1.5: в PostgreSQL advisory-блокировка держится всю инициализацию —
    схему, миграции, бэкфиллы и сиды, а не только create_all: при
    одновременном старте бота и воркера на пустой БД оба процесса
    доходили до сидов (count → INSERT 20 каналов) и до KV-маркера
    бэкфилла, и проигравший ронял старт IntegrityError'ом. Для SQLite
    (advisory-локов нет) сиды дополнительно защищены ON CONFLICT DO
    NOTHING, маркер бэкфилла — перехватом IntegrityError.
    """
    is_pg = engine.dialect.name == "postgresql"
    lock_conn: AsyncConnection | None = None
    if is_pg:
        lock_conn = await engine.connect()
        try:
            await lock_conn.execute(
                text(f"SELECT pg_advisory_lock({_ADVISORY_LOCK_KEY})"))
        except Exception:
            await lock_conn.close()
            raise
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            added = await conn.run_sync(_run_migrations)
            if added:
                log.info("Миграции: добавлено колонок %d", added)
        await backfill_dedup_keys(engine)
        await backfill_searchable(engine)
        # v2.2 T7: ISO-коды стран для старых анкет (по полю country)
        await backfill_country_codes(engine)
        await _seed_channels(engine)
    finally:
        if lock_conn is not None:
            try:
                await lock_conn.execute(
                    text(f"SELECT pg_advisory_unlock({_ADVISORY_LOCK_KEY})"))
            finally:
                await lock_conn.close()


def _seed_stmt(dialect_name: str):
    """INSERT сидов каналов с ON CONFLICT DO NOTHING (v1.5).

    Даже когда два процесса одновременно увидели пустую таблицу (SQLite
    без advisory-локов, старт до захвата лока), дубликат по channels.name
    не роняет старт — лишние строки молча отбрасываются.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    insert = (pg_insert if dialect_name == "postgresql" else sqlite_insert)
    stmt = insert(Channel).values([{"name": name} for name in SEED_CHANNELS])
    return stmt.on_conflict_do_nothing(index_elements=["name"])


async def _seed_channels(engine: AsyncEngine) -> None:
    """Сиды стартовых каналов — только если таблица пуста (админ мог всё
    удалить намеренно); сама вставка — конфликт-устойчивая (v1.5)."""
    from sqlalchemy import func, select

    async with AsyncSession(engine) as s:
        count = await s.scalar(select(func.count()).select_from(Channel))
        if count:
            return
        res = await s.execute(_seed_stmt(engine.dialect.name))
        await s.commit()
        if res.rowcount and res.rowcount > 0:
            log.info("Seed: добавлено %d стартовых каналов парсинга",
                     res.rowcount)


async def backfill_dedup_keys(engine: AsyncEngine,
                              batch: int = 500) -> int:
    """Одноразовый бэкфилл ключей дедупа для старых строк (schema v1).

    Строки с dedup_key='' и непустым contact_value получают пересчитанные
    fingerprint и dedup_key (пачками по 500, чтобы не держать всю таблицу
    в памяти). Идемпотентно: строк с уже заполненным ключом не касается.
    Возвращает число обновлённых строк.

    A4: только username/user_id — у channel-контактов dedup_key по
    определению пустой (нет личного контакта), раньше такие строки
    попадали в выборку и перезаписывались при каждом старте.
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
                       Vacancy.contact_kind.in_(("username", "user_id")),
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


async def backfill_searchable(engine: AsyncEngine) -> None:
    """Одноразовый бэкфилл v1.2: searchable = active для старых строк.

    До разделения флагов деактивация кандидата (active=0) одновременно
    прятала анкету от рекрутеров и выключала ленту. После миграции два
    флага независимы, но чей-то прошлый выбор «спрятаться» терять нельзя:
    всем, кто был выключен, ставится searchable=0 (иначе при ADD COLUMN
    они получили бы DEFAULT TRUE и внезапно всплыли бы в поиске).
    Идемпотентность — KV-маркер bf_searchable_done: без него каждый старт
    затирал бы новые независимые решения пользователей.

    v1.5: маркер ставится устойчиво к гонке — если второй стартующий
    процесс уже закоммитил его (SQLite без advisory-локов), проигравший
    откатывается молча, а не роняет старт IntegrityError'ом по kv.key.
    """
    from sqlalchemy import select, update

    from .models import CandidateProfile, KV
    async with AsyncSession(engine) as s:
        done = await s.scalar(select(KV.value).where(KV.key == "bf_searchable_done"))
        if done:
            return
        res = await s.execute(
            update(CandidateProfile)
            .where(CandidateProfile.active.is_(False),
                   CandidateProfile.searchable.is_(True))
            .values(searchable=False))
        s.add(KV(key="bf_searchable_done", value="1"))
        try:
            await s.commit()
        except IntegrityError:
            # v1.5: маркер уже поставил параллельный процесс — его UPDATE
            # делал то же самое, наш откатывается без последствий
            await s.rollback()
            return
        if res.rowcount:
            log.info("Бэкфилл searchable: скрыто %d ранее выключенных анкет",
                     res.rowcount)


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def backfill_country_codes(engine: AsyncEngine,
                                 batch: int = 500) -> int:
    """v2.2 T7: идемпотентный бэкфилл ISO-кодов стран (как
    backfill_searchable — мягкий, без KV-маркера).

    Для строк с пустым country_code и непустым country выставляем
    geo.country_code(country). Строки с нераспознанным текстом страны
    остаются с пустым кодом и пробуются снова на следующем старте —
    словарь COUNTRIES пополняется, а стоимость повтора копеечная
    (выборка только по пустым кодам). Пагинация по user_id (как в
    backfill_dedup_keys): нераспознанные строки не зацикливают проход.
    Возвращает число обновлённых строк.
    """
    from sqlalchemy import select, update

    from .geo import country_code as code_of
    from .models import CandidateProfile
    updated = 0
    async with AsyncSession(engine) as s:
        last_id = 0
        while True:
            rows = (await s.execute(
                select(CandidateProfile.user_id, CandidateProfile.country)
                .where(CandidateProfile.country_code == "",
                       CandidateProfile.country != "",
                       CandidateProfile.user_id > last_id)
                .order_by(CandidateProfile.user_id).limit(batch))).all()
            if not rows:
                break
            last_id = rows[-1].user_id
            for row in rows:
                code = code_of(row.country)
                if not code:
                    continue
                await s.execute(
                    update(CandidateProfile)
                    .where(CandidateProfile.user_id == row.user_id)
                    .values(country_code=code))
                updated += 1
            await s.commit()
    if updated:
        log.info("Бэкфилл кодов стран: обновлено %d анкет", updated)
    return updated
