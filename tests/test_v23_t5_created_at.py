"""v2.3 T5: User.created_at — UTC независимо от часового пояса PostgreSQL.

Раньше created_at заполнял только server_default=func.now(): в PostgreSQL
это время часового пояса сервера, а вся статистика (воронка, «новых за
24 ч», returned) сравнивала его с наивным UTC из utcnow(). Теперь значение
передаёт ORM (default=utcnow), колонка в БД та же.
"""
from app import repo
from app.models import User, utcnow


async def test_created_at_is_utc(session):
    user = await repo.upsert_user(session, 4242, "u4242")
    await session.commit()
    assert abs((user.created_at - utcnow()).total_seconds()) < 5


def test_created_at_default_is_set():
    """У колонки есть ORM-дефолт: значение задаёт приложение, а не СУБД."""
    assert User.__table__.c.created_at.default is not None
