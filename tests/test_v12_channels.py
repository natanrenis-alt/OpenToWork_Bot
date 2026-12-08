"""Блок G (v1.2): парсер каналов.

G1 — HTTP 429/5xx от t.me/s это «тихий час», а не «канал мёртв»:
fetch_page бросает ChannelTransientError, channels_pass не растит
fail_count; G2 — догон истории пагинацией ?before= до CHANNEL_MAX_PAGES
страниц за проход; G3 — первый проход нового канала ставит только курсор,
без залпа старых постов в модерацию.

v1.3 (T1): fetch_posts больше НЕ фильтрует по курсору `before` — возвращает
все собранные посты (фильтрация — забота вызывающего). Тихий канал (нет
постов новее курсора) больше не выглядит «пустой страницей» и не
отключается сам после ~суток таких проходов.
"""
from __future__ import annotations

import pytest

from app import repo
from app.models import utcnow
from app.tg_channels import ChannelClient, ChannelTransientError, parse_channel_html

ADMIN = 8111750343

VACANCY_TEXT = ("Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 лет, "
                "Django, PostgreSQL. Обязанности: разработка сервиса. "
                "Отклик: @hr_g_test")


def page_html(channel: str, ids: list[int], with_time: str = "2026-12-07T10:00:00+00:00") -> str:
    """Синтетическая страница t.me/s с постами заданных id (новые сверху)."""
    blocks = []
    for pid in ids:
        blocks.append(
            '<div class="tgme_widget_message_wrap">'
            f'<div class="tgme_widget_message" data-post="{channel}/{pid}">'
            '<div class="tgme_widget_message_text js-message_text" dir="auto">'
            f"{VACANCY_TEXT}</div>"
            f'<time datetime="{with_time}"></time>'
            "</div></div>")
    return "<html><body>" + "".join(blocks) + "</body></html>"


def _mk_client(pages: dict[int | None, str]) -> tuple[ChannelClient, list[int | None]]:
    """ChannelClient с подменённым fetch_page: pages[before] → html.
    Возвращает клиент и список запрошенных before (в порядке вызова)."""
    client = ChannelClient()
    calls: list[int | None] = []

    async def fake_fetch_page(name: str, before: int | None = None):
        calls.append(before)
        if before in pages:
            return pages[before], 200, f"https://t.me/s/{name}"
        return "", 200, f"https://t.me/s/{name}"

    client.fetch_page = fake_fetch_page  # type: ignore[method-assign]
    return client, calls


# ---------------------------------------------------------------- G1: 429 без штрафов

class TestTransientStatus:
    @staticmethod
    def _curl(status: int, body: str = ""):
        from types import SimpleNamespace

        async def get(url, headers=None):
            return SimpleNamespace(text=body, status_code=status, url=url)

        return SimpleNamespace(get=get)

    async def test_fetch_page_raises_on_429_and_5xx(self):
        client = ChannelClient()
        client._httpx = None
        for status in (429, 500, 502, 503):
            client._curl = self._curl(status)
            with pytest.raises(ChannelTransientError):
                await client.fetch_page("some_channel")

    async def test_fetch_page_ok_on_200(self):
        client = ChannelClient()
        client._httpx = None
        client._curl = self._curl(200, page_html("c", [1]))
        html, status, _ = await client.fetch_page("some_channel")
        assert status == 200 and parse_channel_html(html)[0]["id"] == 1

    async def test_429_does_not_kill_channel(self, cfg, sessions):
        """100 проходов под троттлингом: fail_count на месте, канал включён
        (раньше 96 таких ответов отключали канал за сутки)."""
        from worker.main import Worker

        max_fails = Worker.CHANNEL_MAX_FAILS
        counter = {"n": 0}

        class ThrottledClient:
            async def fetch_posts(self, name, **kwargs):
                if name == "thr_jobs":  # сид-каналы тоже читаются — не считаем
                    counter["n"] += 1
                raise ChannelTransientError("HTTP 429 от t.me/s")

        async with sessions() as s:
            await repo.add_channel(s, "thr_jobs")
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = ThrottledClient()
        for _ in range(max_fails + 4):  # больше порога смерти
            async with sessions() as s:
                await w.channels_pass(s)
                await s.commit()
        async with sessions() as s:
            ch = await repo.get_channel(s, "thr_jobs")
            assert ch.enabled is True          # «тихий час», не смерть
            assert ch.fail_count == 0          # счётчик не растёт
            assert ch.last_error == ""
        assert counter["n"] == max_fails + 4  # канал читался каждый раз

    async def test_regular_error_still_counts(self, cfg, sessions):
        """Обычные сетевые ошибки продолжают считать fail_count (E2)."""
        from worker.main import Worker

        class DeadClient:
            async def fetch_posts(self, name, **kwargs):
                raise RuntimeError("connection reset")

        async with sessions() as s:
            await repo.add_channel(s, "dead_jobs")
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = DeadClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            ch = await repo.get_channel(s, "dead_jobs")
            assert ch.fail_count == 1
            assert "connection reset" in ch.last_error


# ---------------------------------------------------------------- G2: пагинация

class TestPagination:
    async def test_walks_back_to_cursor(self):
        """Курсор 12: страница 40..21, затем ?before=21 → 20..12 — стоп
        (старейший 12 <= курсора). v1.3: возвращаются ВСЕ собранные посты,
        включая 12 — фильтрация по курсору на вызывающем."""
        client, calls = _mk_client({
            None: page_html("c", list(range(40, 20, -1))),   # 40..21
            21: page_html("c", list(range(20, 11, -1))),     # 20..12
        })
        posts = await client.fetch_posts("c", before=12, max_pages=5,
                                         page_pause=0)
        assert calls == [None, 21]
        ids = [p["id"] for p in posts]
        assert ids == sorted(set(range(12, 41)))  # 12..40 по возрастанию

    async def test_stops_on_partial_page(self):
        """Неполная страница — история кончилась, лишних запросов нет."""
        client, calls = _mk_client({
            None: page_html("c", [5, 4, 3]),
        })
        posts = await client.fetch_posts("c", before=0, max_pages=5,
                                         page_pause=0)
        assert calls == [None]
        assert [p["id"] for p in posts] == [3, 4, 5]

    async def test_max_pages_cap(self):
        """Потолок страниц за проход: больше max_pages не запрашиваем."""
        calls: list[int | None] = []

        async def fake(name, before=None):
            calls.append(before)
            if before is None:
                ids = list(range(100, 80, -1))            # 100..81
            else:
                # честная семантика ?before=N: посты id < N
                ids = list(range(before - 1, before - 21, -1))
            return page_html("c", ids), 200, "u"

        client = ChannelClient()
        client.fetch_page = fake  # type: ignore[method-assign]
        await client.fetch_posts("c", before=0, max_pages=3, page_pause=0)
        assert len(calls) == 3
        assert calls == [None, 81, 61]

    async def test_transient_on_first_page_raises(self):
        class Throttled:
            async def fetch_page(self, name, before=None):
                raise ChannelTransientError("HTTP 429")

        client = ChannelClient()
        client.fetch_page = Throttled().fetch_page  # type: ignore[method-assign]
        with pytest.raises(ChannelTransientError):
            await client.fetch_posts("c")

    async def test_transient_on_later_page_returns_collected(self):
        """Троттлинг на 2-й странице: возвращаем уже собранное, канал
        считается прочитанным."""
        client, calls = _mk_client({
            None: page_html("c", list(range(40, 20, -1))),
        })

        async def throttled(name, before=None):
            calls.append(before)
            if before is None:
                return pages_first, 200, "u"
            raise ChannelTransientError("HTTP 429")

        pages_first = page_html("c", list(range(40, 20, -1)))
        client.fetch_page = throttled  # type: ignore[method-assign]
        posts = await client.fetch_posts("c", before=0, max_pages=5,
                                         page_pause=0)
        assert len(calls) == 2
        assert [p["id"] for p in posts] == list(range(21, 41))

    async def test_dedup_across_pages(self):
        """Пересечение страниц (пост на границе в обеих) не даёт дублей.
        v1.3: пост 15 (не новее курсора) тоже возвращается."""
        client, _ = _mk_client({
            None: page_html("c", list(range(40, 20, -1))),
            21: page_html("c", list(range(22, 14, -1))),  # 22..15
        })
        posts = await client.fetch_posts("c", before=15, max_pages=3,
                                         page_pause=0)
        ids = [p["id"] for p in posts]
        assert len(ids) == len(set(ids))
        assert ids == sorted(set(range(15, 41)))


# ------------------------------------------ v1.3 (T1): тихий канал жив

class TestQuietChannel:
    async def test_quiet_channel_is_not_failed(self, cfg, sessions, monkeypatch):
        """Канал без новых постов: fetch_posts возвращает посты не новее
        курсора (раньше []), воркер не растит fail_count — канал не
        отключается сам после ~суток таких проходов (T1)."""
        from worker.main import Worker

        monkeypatch.setattr(Worker, "CHANNEL_MAX_FAILS", 2)
        # страница с постами 80..61, все старее курсора 100
        client, _ = _mk_client({
            None: page_html("quiet_jobs", list(range(80, 60, -1))),
        })

        async with sessions() as s:
            await repo.add_channel(s, "quiet_jobs")
            await repo.set_channel_cursor(s, "quiet_jobs", 100)
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = client
        for _ in range(3):  # больше порога смерти (2)
            async with sessions() as s:
                await w.channels_pass(s)
                await s.commit()
        async with sessions() as s:
            ch = await repo.get_channel(s, "quiet_jobs")
            assert ch.enabled is True       # не отключён сам
            assert ch.fail_count == 0       # ни одной «неудачи»
            assert ch.last_post_id == 100   # курсор не съехал назад
            assert await repo.pending_unpushed(s) == []  # вставок нет

    async def test_no_new_posts_returns_collected(self, cfg, sessions):
        """fetch_posts с курсором выше всех постов возвращает все собранные
        посты, а не [] (именно [] раньше считалось пустой страницей)."""
        client, calls = _mk_client({
            None: page_html("c", [5, 4, 3]),
        })
        posts = await client.fetch_posts("c", before=10, max_pages=1,
                                         page_pause=0)
        assert calls == [None]
        assert [p["id"] for p in posts] == [3, 4, 5]

    async def test_catchup_short_of_cursor_warns(self, caplog):
        """Потолок страниц сработал раньше курсора: warning про возможную
        потерю постов (T1 п.3)."""
        import logging

        client, _ = _mk_client({
            None: page_html("c", list(range(40, 20, -1))),  # 40..21, полная
        })
        with caplog.at_level(logging.WARNING, logger="otw.channels"):
            posts = await client.fetch_posts("c", before=10, max_pages=1,
                                             page_pause=0)
        assert [p["id"] for p in posts] == list(range(21, 41))
        assert any("догон не дошёл до курсора 10" in r.message
                   and "самый старый id 21" in r.message
                   for r in caplog.records)

    async def test_catchup_reached_cursor_no_warning(self, caplog):
        """Догон дошёл до курсора — предупреждения нет."""
        import logging

        client, _ = _mk_client({
            None: page_html("c", list(range(40, 20, -1))),   # 40..21
            21: page_html("c", list(range(20, 11, -1))),     # 20..12
        })
        with caplog.at_level(logging.WARNING, logger="otw.channels"):
            posts = await client.fetch_posts("c", before=12, max_pages=5,
                                             page_pause=0)
        assert posts[0]["id"] == 12
        assert not any("догон не дошёл" in r.message for r in caplog.records)


# ---------------------------------------------------------------- G3: первое чтение

class TestFirstRead:
    async def test_first_pass_sets_cursor_without_flood(self, cfg, sessions):
        """Новый канал: первый проход ставит курсор на максимум страницы,
        в модерацию уходит ноль постов (раньше — до 20 за раз)."""
        from worker.main import Worker

        posts = [{"id": pid, "created_at": utcnow().isoformat()[:19],
                  "text": VACANCY_TEXT} for pid in range(20, 0, -1)]

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                assert kwargs["max_pages"] == 1  # первое чтение — одна страница
                assert kwargs["before"] is None
                return posts if name == "new_jobs" else []

        async with sessions() as s:
            await repo.add_channel(s, "new_jobs")
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            ch = await repo.get_channel(s, "new_jobs")
            assert ch.last_post_id == 20
            assert ch.fail_count == 0
            assert await repo.pending_unpushed(s) == []

    async def test_second_pass_inserts_new_only(self, cfg, sessions):
        """После «подписки» вставляются только посты новее курсора."""
        from worker.main import Worker

        fresh = utcnow().isoformat()[:19]
        posts = [{"id": 5, "created_at": fresh, "text": VACANCY_TEXT}]

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                return posts if name == "new_jobs" else []

        async with sessions() as s:
            await repo.add_channel(s, "new_jobs")
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        posts.append({"id": 7, "created_at": fresh, "text": VACANCY_TEXT})
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            vacs = await repo.pending_unpushed(s)
            assert [v.external_id for v in vacs] == ["tg:new_jobs/7"]

    async def test_backfill_catchup_after_downtime(self, cfg, sessions):
        """Простой воркера: за проход догоняем несколько страниц ?before=,
        посты между курсором и первой страницей не теряются (G2)."""
        from worker.main import Worker

        fresh = utcnow().isoformat()[:19]
        # уникальный текст — иначе дедуп по fingerprint съест 32 из 33
        posts = [{"id": pid, "created_at": fresh,
                  "text": f"Senior Python Developer #{pid}\nУдалённо, "
                          "3000-5000$\nОпыт от 3 лет, Django, PostgreSQL. "
                          "Обязанности: разработка сервиса. Отклик: @hr_g_test"}
                 for pid in range(45, 10, -1)]  # 45..11

        class FakeClient:
            async def fetch_posts(self, name, *, before=None, max_pages=1,
                                  page_pause=1.5):
                # v1.3: fetch_posts возвращает все собранные посты,
                # фильтрация по курсору — на воркере
                if name != "catchup_jobs":
                    return []
                return posts

        async with sessions() as s:
            await repo.add_channel(s, "catchup_jobs")
            await repo.set_channel_cursor(s, "catchup_jobs", 12)
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        async with sessions() as s:
            vacs = await repo.pending_unpushed(s, limit=200)
            ids = sorted(int(v.external_id.split("/")[-1]) for v in vacs)
            assert ids == list(range(13, 46))  # 33 поста за один проход
            ch = await repo.get_channel(s, "catchup_jobs")
            assert ch.last_post_id == 45
