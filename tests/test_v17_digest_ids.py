"""v1.7 T4: лёгкая выборка получателей дайджеста — digest_due_user_ids.

run_digests использует от получателей только user_id, а старая
digest_due_candidates грузила целые ORM-профили (about до 4000 символов)
всех подписчиков режима и фильтровала окно last_digest_at в Python.
Новая функция выбирает только id с теми же условиями и фильтром окна
в SQL. Старая остаётся (её используют тесты) — оба результата должны
совпадать по множеству для daily и weekly.
"""
from datetime import timedelta

from app import repo
from app.models import utcnow

CAND = dict(display_name="C", title="Python Dev", about="x" * 100,
            roles=["python"], levels=["senior"])


async def _mk(s, uid: int, *, frequency: str, last_digest_at=None,
              active: bool = True, blocked: bool = False,
              banned: bool = False) -> None:
    await repo.upsert_user(s, uid, f"u{uid}")
    if blocked:
        await repo.mark_blocked(s, uid, True)
    if banned:
        await repo.set_banned(s, uid, True)
    await repo.set_candidate(
        s, uid, frequency=frequency, active=active, **CAND)
    if last_digest_at is not None:
        c = await repo.get_candidate(s, uid)
        c.last_digest_at = last_digest_at
    await s.flush()


class TestDigestDueUserIds:
    async def test_same_set_as_heavy_version(self, session):
        """Набор кандидатов (NULL, 19 ч, 21 ч, blocked, banned, inactive,
        другая frequency): digest_due_user_ids и digest_due_candidates
        возвращают одно и то же множество — для daily и weekly."""
        now = utcnow()
        async with session:
            await _mk(session, 101, frequency="daily", last_digest_at=None)
            await _mk(session, 102, frequency="daily",
                      last_digest_at=now - timedelta(hours=19))
            await _mk(session, 103, frequency="daily",
                      last_digest_at=now - timedelta(hours=21))
            await _mk(session, 104, frequency="daily",
                      last_digest_at=now - timedelta(days=7),
                      blocked=True)
            await _mk(session, 105, frequency="daily",
                      last_digest_at=now - timedelta(days=7),
                      banned=True)
            await _mk(session, 106, frequency="daily",
                      last_digest_at=now - timedelta(days=7),
                      active=False)
            await _mk(session, 107, frequency="weekly",
                      last_digest_at=now - timedelta(days=7))
            # weekly-кандидаты с окном 6 дней
            await _mk(session, 201, frequency="weekly",
                      last_digest_at=now - timedelta(days=5))
            await _mk(session, 202, frequency="weekly",
                      last_digest_at=now - timedelta(days=6))
            await _mk(session, 203, frequency="weekly",
                      last_digest_at=now - timedelta(days=7))
            await session.commit()

        for mode in ("daily", "weekly"):
            light = set(await repo.digest_due_user_ids(session, mode))
            heavy = {c.user_id
                     for c in await repo.digest_due_candidates(session, mode)}
            assert light == heavy, mode

        # точные ожидания daily: окно 20 ч (NULL и 21ч — пора; 19ч — нет)
        assert set(await repo.digest_due_user_ids(session, "daily")) == {
            101, 103}
        # weekly: окно 6 дней (107 — 7д, 202 — 6д, 203 — 7д: пора; 201 — 5д: нет)
        assert set(await repo.digest_due_user_ids(session, "weekly")) == {
            107, 202, 203}

    async def test_empty_db(self, session):
        assert await repo.digest_due_user_ids(session, "daily") == []
        assert await repo.digest_due_user_ids(session, "weekly") == []
