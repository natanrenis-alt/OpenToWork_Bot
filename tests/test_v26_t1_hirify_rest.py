"""v2.6 T1: клиент hirify на официальном REST API.

Проверки: чистка устаревших фильтров (422), серверный фильтр бесплатного
ведра contact_types=telegram, анти-скрейпинг (потолок 3 страницы,
остановка по last_page), деградация фильтра после 422, квоты/429/бюджет,
детали публичны (без cookie).
"""
from __future__ import annotations

import pytest  # noqa: F401 — маркеры asyncio подтягиваются из pytest.ini

from worker.hirify import Card, HirifyClient


class FakeResp:
    def __init__(self, status: int = 200, payload=None, cookies=None):
        self.status_code = status
        self._payload = payload
        self.cookies = cookies or {}

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSync:
    """Синхронная «сессия» для HirifyClient (сеть не трогаем)."""

    def __init__(self, pages: dict[int, FakeResp] | None = None,
                 status_by_params: dict[str, int] | None = None):
        self.get_calls: list[tuple[str, dict | None]] = []
        self.pages = pages or {}
        self.status_by_params = status_by_params or {}

    def get(self, url, params=None, headers=None, timeout=None):
        self.get_calls.append((url, params))
        page = (params or {}).get("page", 1)
        # спец-ответ по содержимому параметров (напр. 422 на contact_types)
        for frag, status in self.status_by_params.items():
            if frag in (params or {}):
                return FakeResp(status)
        return self.pages.get(page, FakeResp(200, {"data": [], "last_page": 1}))


def _client(fake: FakeSync) -> HirifyClient:
    c = HirifyClient(min_gap=0, daily_budget=100)
    c._sync = fake
    return c


def _page(*items: dict, last_page: int = 1) -> FakeResp:
    return FakeResp(200, {"data": list(items), "last_page": last_page,
                          "next_page_url": None})


class TestCleanParams:
    def test_deprecated_removed(self):
        assert "remote_type" not in HirifyClient._clean_params(
            "remote_type=global&work_format=remote")

    def test_kept(self):
        assert HirifyClient._clean_params(
            "work_format=remote&worldwide_remote=true") == {
            "work_format": "remote", "worldwide_remote": "true"}


class TestFetchCatalog:
    async def test_free_only_filter_added(self):
        fake = FakeSync(pages={1: _page()})
        c = _client(fake)
        await c.fetch_catalog("work_format=remote")
        url, params = fake.get_calls[0]
        assert url.endswith("/api/vacancies")
        assert params["contact_types"] == "telegram"
        assert params["work_format"] == "remote"

    async def test_free_only_off(self):
        fake = FakeSync(pages={1: _page()})
        c = HirifyClient(min_gap=0, free_only=False)
        c._sync = fake
        await c.fetch_catalog("work_format=remote")
        assert "contact_types" not in fake.get_calls[0][1]

    async def test_pages_capped_at_three(self):
        # сервер говорит last_page=10 — всё равно не глубже 3 (анти-скрейпинг)
        fake = FakeSync(pages={
            i: FakeResp(200, {"data": [{"id": i}], "last_page": 10,
                              "next_page_url": "x"}) for i in (1, 2, 3)})
        c = _client(fake)
        cards = await c.fetch_catalog("", pages=5)
        assert len(fake.get_calls) == 3
        assert [x.vacancy_id for x in cards] == [1, 2, 3]

    async def test_stops_at_last_page(self):
        fake = FakeSync(pages={
            1: FakeResp(200, {"data": [{"id": 1}], "last_page": 1,
                              "next_page_url": None})})
        c = _client(fake)
        cards = await c.fetch_catalog("", pages=3)
        assert len(fake.get_calls) == 1
        assert len(cards) == 1

    async def test_422_drops_contact_filter_and_retries(self):
        """Сервер однажды отклонил contact_types — повторяем БЕЗ него,
        следующие проходы фильтр больше не отправляют."""
        fake = FakeSync(pages={1: _page({"id": 5, "source": "telegram"})})
        fake.status_by_params = {"contact_types": 422}
        c = _client(fake)
        cards = await c.fetch_catalog("work_format=remote")
        # первый вызов с фильтром (422), второй — без него
        assert fake.get_calls[0][1]["contact_types"] == "telegram"
        assert "contact_types" not in fake.get_calls[1][1]
        assert len(cards) == 1
        await c.fetch_catalog("work_format=remote")
        # фильтр больше не отправляется вовсе
        assert "contact_types" not in fake.get_calls[-1][1]

    async def test_429_breaks_quietly(self):
        fake = FakeSync()
        fake.status_by_params = {"page": 429}
        c = _client(fake)
        cards = await c.fetch_catalog("")  # не бросает — страница пропущена
        assert cards == []

    async def test_budget_exhausted_no_network(self):
        fake = FakeSync()
        c = HirifyClient(min_gap=0, daily_budget=1)
        c._sync = fake
        fake.pages = {1: _page({"id": 1})}
        cards = await c.fetch_catalog("", pages=1)  # 1 запрос — бюджет потрачен
        assert len(cards) == 1
        cards2 = await c.fetch_catalog("", pages=1)  # бюджета нет — тихо пусто
        assert cards2 == []
        assert len(fake.get_calls) == 1  # в сеть больше НЕ ходили


class TestDetail:
    async def test_public_no_cookie(self):
        """Детали публичны: cookie в заголовках не отправляется."""
        fake = FakeSync()
        fake.pages = {}
        fake.status_by_params = {}
        c = _client(fake)
        c.cookie = "session=secret"

        # подменяем ответ на деталь
        class _DetailSync(FakeSync):
            def get(self, url, params=None, headers=None, timeout=None):
                self.get_calls.append((url, params))
                self.last_headers = headers
                return FakeResp(200, {"clear_text": "текст", "slug": "x"})

        d = _DetailSync()
        c._sync = d
        data = await c.fetch_detail("123-dev")
        assert data["clear_text"] == "текст"
        assert d.get_calls[0][0].endswith("/api/vacancies/123-dev")
        assert "Cookie" not in (d.last_headers or {})


class TestCardFromRaw:
    def test_fields(self):
        card = Card.from_raw({
            "id": 42, "slug": "42-dev", "title": "Dev", "company_title": "Co",
            "source": "telegram", "is_potential_scam": True,
            "created_at": "2026-12-01T10:00:00Z",
        })
        assert card.vacancy_id == 42
        assert card.is_scam
        assert card.source == "telegram"
        assert card.public_url == "https://hirify.me/jobs/42-dev"
