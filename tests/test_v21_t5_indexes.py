"""v2.1 T5: индексы под горячие запросы.

delete_expired_vacancies фильтрует по одному posted_at (составной
(status, posted_at) ей не подходит); запросы рекрутера идут по
author_user_id без индекса; delete_stale_fsm — по fsm_records.updated_at;
instant_day_counts — по (user_id, sent_at). Индексы объявлены и в
__table_args__ моделей (create_all), и в _MIGRATION_INDEXES
(CREATE INDEX IF NOT EXISTS — для существующих баз). Тест
диалект-независимый: работает на SQLite и на PostgreSQL
(TEST_DATABASE_URL), проверка через sqlalchemy.inspect.
"""
from sqlalchemy import inspect

EXPECTED = {
    "vacancies": {"ix_vacancies_posted_at", "ix_vacancies_author_status"},
    "fsm_records": {"ix_fsm_records_updated_at"},
    "sent_vacancies": {"ix_sent_vacancies_user_sent"},
}


class TestIndexes:
    async def test_all_indexes_present_after_init_db(self, engine):
        """После init_db (create_all + миграции) все 4 индекса видны
        инспектору — на любом диалекте."""
        async with engine.connect() as conn:
            for table, names in EXPECTED.items():
                got = await conn.run_sync(
                    lambda c, t=table: {i["name"]
                                        for i in inspect(c).get_indexes(t)})
                missing = names - got
                assert not missing, (table, "нет индексов", sorted(missing),
                                     "есть", sorted(got))

    async def test_index_columns(self, engine):
        """Состав составных индексов: (author_user_id, status) и
        (user_id, sent_at) — в порядке объявления."""
        async with engine.connect() as conn:
            vac = {i["name"]: i["column_names"]
                   for i in await conn.run_sync(
                       lambda c: inspect(c).get_indexes("vacancies"))}
            sent = {i["name"]: i["column_names"]
                    for i in await conn.run_sync(
                        lambda c: inspect(c).get_indexes("sent_vacancies"))}
        assert vac["ix_vacancies_author_status"] == ["author_user_id", "status"]
        assert sent["ix_sent_vacancies_user_sent"] == ["user_id", "sent_at"]
