"""P0-1: регресс-тесты нормализации DATABASE_URL (Railway отдаёт postgres://)."""
from sqlalchemy.ext.asyncio import AsyncEngine

from app.db import make_engine, normalize_db_url


class TestNormalizeDbUrl:
    def test_postgres_scheme_to_asyncpg(self):
        assert normalize_db_url(
            "postgres://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"

    def test_postgresql_scheme_to_asyncpg(self):
        assert normalize_db_url(
            "postgresql://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"

    def test_asyncpg_scheme_untouched(self):
        url = "postgresql+asyncpg://u:p@host:5432/db"
        assert normalize_db_url(url) == url

    def test_sqlite_untouched(self):
        url = "sqlite+aiosqlite:///./data/db.sqlite"
        assert normalize_db_url(url) == url

    def test_sslmode_require_mapped(self):
        # asyncpg не знает sslmode — переносим в ssl=require
        assert normalize_db_url(
            "postgresql://u:p@host:5432/db?sslmode=require"
        ) == "postgresql+asyncpg://u:p@host:5432/db?ssl=require"

    def test_sslmode_disable_dropped(self):
        assert normalize_db_url(
            "postgres://u:p@host/db?sslmode=disable") == "postgresql+asyncpg://u:p@host/db"

    def test_other_params_kept(self):
        out = normalize_db_url(
            "postgresql://u:p@host/db?sslmode=require&application_name=otw")
        assert "ssl=require" in out and "application_name=otw" in out


class TestMakeEngine:
    def test_railway_postgres_url_creates_asyncpg_engine(self):
        """Главный регресс: make_engine не падает на Railway-URL и даёт asyncpg."""
        eng: AsyncEngine = make_engine("postgres://u:p@host:5432/railway")
        assert eng.dialect.name == "postgresql"
        assert eng.dialect.driver == "asyncpg"
        assert "asyncpg" in eng.url.render_as_string()

    def test_postgresql_url_with_sslmode_creates_engine(self):
        eng = make_engine("postgresql://u:p@host:5432/railway?sslmode=require")
        assert eng.dialect.driver == "asyncpg"

    def test_sqlite_engine_still_works(self):
        eng = make_engine("sqlite+aiosqlite:///./data/test_norm.db")
        assert eng.dialect.name == "sqlite"
