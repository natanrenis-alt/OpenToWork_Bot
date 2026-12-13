"""v2.6 T3: анонимное чтение чатов embed-виджетами (без бота в чате).

Проверки: парсер embed-страниц (пост / «не найдено» / служебное без
текста / reply-цитата / якорь-контакт / ISO-даты), архипелаг-поиск
верха GroupWebReader.find_top (якорная сетка → мост с эскалацией →
бисекция → верификация: дыры в десятки тысяч id, острова, тихие и
пустые чаты), окно скана scan_above, стадия воркера groups_pass
(первый проход — курсор + догон хвоста; окна растут и сбрасываются;
ре-анкор не чаще раза в сутки; правки «вакансия закрыта» перепроверкой;
изоляция транзиентов t.me), ключ «groups» в пульсе run_once.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import repo
from app.group_sources import ingest_group_message
from app.models import Vacancy
from app.tg_groups import GroupWebReader, _parse_dt, parse_embed_html
from worker.main import Worker

RU_VACANCY = (
    "Ищем Middle Python-разработчика в iGaming.\n"
    "Работа полностью удалённая.\n"
    "Зарплата: 3000$.\n"
    "Опыт от 2 лет, FastAPI, PostgreSQL.\n"
    "Пишите @hr_contact"
)
EN_VACANCY = (
    "We are hiring Middle Python Developer, fully remote.\n"
    "Salary: $3000. Experience 2+ years.\n"
    "Contact @hr_contact"
)
RU_OFFICE = RU_VACANCY.replace(
    "Работа полностью удалённая.", "Офис в Лимассоле, 5 дней в неделю.")
RU_VACANCY_2 = (
    "Ищем Senior QA Engineer в финтех.\n"
    "Полная удалёнка из любой точки мира.\n"
    "Зарплата 2800$.\n"
    "Опыт от 3 лет, Selenium, pytest.\n"
    "Пишите @qa_contact"
)

NOT_FOUND_HTML = (
    '<html><body><div class="tgme_page_title">CY iT HR</div>'
    '<div class="tgme_page_extra">44 579 members</div>'
    '<a class="tgme_action_button_new">View Post</a>'
    "</body></html>"
)


def _fresh_dt() -> str:
    """Дата поста «2 дня назад» — попадание в поиске верха считается
    свежим, хвост тишины над ним короткий (детерминизм тестов)."""
    return (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()


def embed_html(name: str, mid: int, text: str,
               dt: str | None = None,
               contact_href: str = "", reply: str = "") -> str:
    """Компактный шаблон реальной страницы виджета t.me/<name>/<id>."""
    if dt is None:
        dt = _fresh_dt()
    parts = [
        '<html><body><div class="tgme_widget_message_wrap">',
        f'<div class="tgme_widget_message text_not_supported_wrap '
        f'js-widget_message" data-post="{name}/{mid}">',
        '<div class="tgme_widget_message_author accent_color">'
        f'<a href="https://t.me/{name}">CY iT HR</a></div>',
    ]
    if reply:
        parts.append(
            '<div class="tgme_widget_message_reply">'
            '<div class="tgme_widget_message_text js-message_reply_text">'
            f"{reply}</div></div>")
    body = text.replace("\n", "<br/>").replace("!", "&#33;")
    parts.append(
        '<div class="tgme_widget_message_bubble">'
        '<div class="tgme_widget_message_text js-message_text">'
        f'{body}'
        + (f'<a href="{contact_href}">контакт для связи</a>'
           if contact_href else "")
        + "</div>"
        '<div class="tgme_widget_message_date">'
        f'<time datetime="{dt}"></time></div></div>')
    parts.append("</div></div></body></html>")
    return "".join(parts)


class FakeClient:
    """Транспорт с картой видимых сообщений: {id: text} (без — «не найдено»)."""

    def __init__(self, visible: dict[int, str] | set[int]) -> None:
        self.posts = (visible if isinstance(visible, dict)
                      else {mid: "пост чата" for mid in visible})
        self.calls: list[int] = []

    async def fetch_embed(self, name: str, mid: int) -> str:
        self.calls.append(mid)
        if mid in self.posts:
            return embed_html(name, mid, self.posts[mid])
        return NOT_FOUND_HTML


# ------------------------------------------------------------ парсер


class TestParseEmbed:
    def test_found(self):
        p = parse_embed_html(
            embed_html("cyprusithr", 98724,
                       "#vacancy #remote\nИщем QA, удалённо.\nЗп 3000$",
                       dt="2026-12-10T09:15:00+00:00"),
            "cyprusithr")
        assert p == {"id": 98724,
                     "text": "#vacancy #remote\nИщем QA, удалённо.\nЗп 3000$",
                     "created_at": "2026-12-10T09:15:00+00:00"}

    def test_html_entity_decoded(self):
        p = parse_embed_html(embed_html("c", 5, "Вакансия! Удалённо!"), "c")
        assert p["text"] == "Вакансия! Удалённо!"

    def test_parse_dt_variants(self):
        assert _parse_dt("2026-12-10T09:15:00+00:00") is not None
        assert _parse_dt("2026-12-10 09:15:00") is not None
        assert _parse_dt("2026-12-10T09:15:00Z") is not None
        assert _parse_dt("garbage") is None
        assert _parse_dt("") is None
        dt = _parse_dt("2026-12-10T09:15:00+03:00")
        assert dt is not None and dt.utcoffset() == timedelta(hours=3)

    def test_not_found(self):
        assert parse_embed_html(NOT_FOUND_HTML, "cyprusithr") is None
        assert parse_embed_html("", "cyprusithr") is None

    def test_service_message_no_text(self):
        """Служебное сообщение рендерится без текста: валидный id, пустой
        text — курсор чата через него проходит (не «не найдено»)."""
        html = ('<div class="tgme_widget_message js-widget_message" '
                'data-post="cyprusithr/98730">'
                '<time datetime="2026-12-11T00:00:00+00:00"></time></div>')
        p = parse_embed_html(html, "cyprusithr")
        assert p == {"id": 98730, "text": "",
                     "created_at": "2026-12-11T00:00:00+00:00"}

    def test_reply_quote_not_captured(self):
        """Reply-цитата (js-message_reply_text) не подмешивается в текст."""
        p = parse_embed_html(
            embed_html("c", 7, "Наш текст поста, удалённо, @hr",
                       reply="цитата ответа, офис"),
            "c")
        assert "цитата" not in p["text"]
        assert p["text"] == "Наш текст поста, удалённо, @hr"

    def test_contact_anchor_appended(self):
        """Якорь «контакт для связи» на t.me/<user> → строка «✉️ Контакт»
        (как у канального экстрактора); ссылка на сам чат — не контакт."""
        p = parse_embed_html(
            embed_html("cyprusithr", 9, "Ищем DevOps, удалённо, зп 5000$",
                       contact_href="https://t.me/hr_guy"),
            "cyprusithr")
        assert "✉️ Контакт: @hr_guy" in p["text"]
        # ссылка на сам чат контактом не становится
        p2 = parse_embed_html(
            embed_html("cyprusithr", 10, "Ищем DevOps, удалённо",
                       contact_href="https://t.me/cyprusithr"),
            "cyprusithr")
        assert "Контакт" not in p2["text"]


# --------------------------------------------------------- поиск верха


class TestFindTop:
    def _reader(self, visible) -> tuple[GroupWebReader, FakeClient]:
        client = FakeClient(visible)
        return GroupWebReader(client, "cyprusithr", pause=0.0), client

    @pytest.mark.asyncio
    async def test_dense_top_with_holes(self):
        """Живой чат как cyprusithr: старый остров на 1к и плотный
        кластер на 120000..121400 (дырки каждые 13 id), между ними —
        дыра в 118 000 id. Мост шагом 1000 пересекает дыру (якорь —
        1000, кластер шире шага моста — гарантированное попадание),
        бисекция+верификация доводят верх точно до 121400."""
        visible = {1000: "старое"}
        for mid in range(120000, 121401):
            if mid % 13:
                visible[mid] = "пост"
        reader, client = self._reader(visible)
        top = await reader.find_top(jitter=0)
        assert top == 121400
        assert len(client.calls) < 400  # бюджет поиска не исчерпан

    @pytest.mark.asyncio
    async def test_empty_chat(self):
        reader, _ = self._reader({})
        assert await reader.find_top(jitter=0) == 0

    @pytest.mark.asyncio
    async def test_small_quiet_chat(self):
        """Малый чат: якорь 256, кластер прямо над ним дорезается
        бисекцией [256, 1256] до точного верха 299."""
        reader, _ = self._reader(set(range(250, 300)))
        assert await reader.find_top(jitter=0) == 299

    @pytest.mark.asyncio
    async def test_island_behind_hole(self):
        """Остров за дырой в тысячи id ловится мостом (шаг 1000):
        якорь 1000, следующий кластер 5000..5010."""
        visible = set(range(1000, 1006)) | set(range(5000, 5011))
        reader, _ = self._reader(visible)
        assert await reader.find_top(jitter=0) == 5010

    @pytest.mark.asyncio
    async def test_anchor_above_everything(self):
        """Якорь выше реального верха не путает поиск: сетка отдаёт самый
        высокий видимый якорь, мост сверху пуст — верх = якорь."""
        reader, _ = self._reader({1000: "одиночный пост"})
        assert await reader.find_top(jitter=0) == 1000

    @pytest.mark.asyncio
    async def test_jitter_moves_grid_phase(self):
        """Кластер между узлами сетки без джиттера, с джиттером — попадание
        (суточные ре-анкоры с разными фазами вылавливают узкие кластеры)."""
        # кластер 12345..12400 — между узлами 12000/13000 без сдвига,
        # шаг моста от якоря 1000: узлы 2000+1000k → 12000, 13000 мимо
        visible = {1000: "якорь"}
        visible.update({mid: "пост" for mid in range(12345, 12401)})
        reader, _ = self._reader(visible)
        assert await reader.find_top(jitter=0) == 1000  # фаза не легла
        reader2, _ = self._reader(visible)
        assert await reader2.find_top(jitter=350) == 12400  # сдвиг сетки


class TestScanAbove:
    @pytest.mark.asyncio
    async def test_window_with_holes(self):
        reader = GroupWebReader(FakeClient({101: "a", 103: "b", 105: "c"}),
                                "cyprusithr", pause=0.0)
        posts, top = await reader.scan_above(100, 10)
        assert [p["id"] for p in posts] == [101, 103, 105]
        assert top == 105

    @pytest.mark.asyncio
    async def test_empty_window(self):
        reader = GroupWebReader(FakeClient({}), "cyprusithr", pause=0.0)
        posts, top = await reader.scan_above(100, 10)
        assert posts == [] and top == 100


# ------------------------------------------------------- стадия воркера


class FakeReader:
    """Заглушка читателя для groups_pass: карта постов + scripted top."""

    def __init__(self) -> None:
        self.visible: dict[int, dict] = {}
        self.find_top_result = 0
        self.calls: list = []

    async def fetch_message(self, mid: int) -> dict | None:
        self.calls.append(mid)
        return self.visible.get(mid)

    async def scan_above(self, cursor: int, window: int | None = None):
        w = window or 25
        posts = [self.visible[mid]
                 for mid in range(cursor + 1, cursor + 1 + w)
                 if mid in self.visible]
        return posts, max((p["id"] for p in posts), default=cursor)

    async def find_top(self) -> int:
        self.calls.append("find_top")
        return self.find_top_result


def make_worker(cfg, reader: FakeReader | None = None) -> Worker:
    w = Worker(replace(cfg, group_sources=("cyprusithr",)),
               channel_pause=0)
    if reader is not None:
        w._group_readers["cyprusithr"] = reader
    return w


def post(mid: int, text: str, dt: str = "2026-12-12T10:00:00+00:00") -> dict:
    return {"id": mid, "text": text, "created_at": dt}


class TestGroupsPass:
    @pytest.mark.asyncio
    async def test_first_pass_anchor_and_backfill(self, cfg, sessions):
        """Первый проход: поиск верха → курсор; догон хвоста вниз от
        верха идёт через общий конвейер (RU+удалёнка — вставлено,
        EN/офис — отсеяны с причинами)."""
        reader = FakeReader()
        reader.find_top_result = 1000
        reader.visible = {
            990: post(990, RU_VACANCY),
            995: post(995, EN_VACANCY),
            1000: post(1000, RU_OFFICE),
        }
        w = make_worker(cfg, reader)
        try:
            async with sessions() as s:
                ins, skip = await w.groups_pass(s)
                await s.commit()
        finally:
            await w.stop()
        assert (ins, skip) == (1, 2)
        assert w._pass_reasons == {"lang": 1, "not_remote": 1}
        async with sessions() as s:
            assert await repo.kv_get(s, "group_web_cursor:cyprusithr") \
                == "1000"
            v = (await s.execute(select(Vacancy).where(
                Vacancy.external_id == "tg:cyprusithr/990"))).scalar_one()
            assert v.status == "pending"
            assert v.url == "https://t.me/cyprusithr/990"

    @pytest.mark.asyncio
    async def test_first_pass_top_not_found(self, cfg, sessions):
        reader = FakeReader()  # find_top → 0
        w = make_worker(cfg, reader)
        try:
            async with sessions() as s:
                assert await w.groups_pass(s) == (0, 0)
                await s.commit()
        finally:
            await w.stop()
        async with sessions() as s:
            assert await repo.kv_get(s, "group_web_cursor:cyprusithr") \
                is None

    @pytest.mark.asyncio
    async def test_second_pass_scan_and_cursor(self, cfg, sessions):
        async with sessions() as s:
            await repo.kv_set(s, "group_web_cursor:cyprusithr", "1000")
            await s.commit()
        reader = FakeReader()
        reader.visible = {
            1002: post(1002, RU_VACANCY),
            1005: post(1005, RU_VACANCY_2),
        }
        w = make_worker(cfg, reader)
        try:
            async with sessions() as s:
                ins, skip = await w.groups_pass(s)
                await s.commit()
        finally:
            await w.stop()
        assert (ins, skip) == (2, 0)
        async with sessions() as s:
            assert await repo.kv_get(s, "group_web_cursor:cyprusithr") \
                == "1005"
        assert w._group_windows["cyprusithr"] == w.cfg.group_web_window

    @pytest.mark.asyncio
    async def test_empty_pass_grows_window(self, cfg, sessions):
        async with sessions() as s:
            await repo.kv_set(s, "group_web_cursor:cyprusithr", "1000")
            await s.commit()
        reader = FakeReader()  # ничего нового
        w = make_worker(cfg, reader)
        try:
            async with sessions() as s:
                await w.groups_pass(s)
                await s.commit()
                await w.groups_pass(s)
                await s.commit()
        finally:
            await w.stop()
        # 25 → 50 → 100: тихий чат — окно растёт геометрически
        assert w._group_windows["cyprusithr"] == 100
        async with sessions() as s:
            assert await repo.kv_get(s, "group_web_cursor:cyprusithr") \
                == "1000"

    @pytest.mark.asyncio
    async def test_recheck_closes_edited_post(self, cfg, sessions):
        """Перепроверка id под курсором: правка «вакансия закрыта»
        закрывает одобренную вакансию (F3-лайт для веб-пути)."""
        async with sessions() as s:
            await ingest_group_message(s, cfg, "cyprusithr", 995,
                                       RU_VACANCY,
                                       datetime.now(timezone.utc))
            v = (await s.execute(select(Vacancy).where(
                Vacancy.external_id == "tg:cyprusithr/995"))).scalar_one()
            v.status = "approved"
            await repo.kv_set(s, "group_web_cursor:cyprusithr", "1000")
            await s.commit()
        reader = FakeReader()
        reader.visible = {
            995: post(995, "Вакансия закрыта, спасибо всем!"),
            1002: post(1002, RU_VACANCY_2),
        }
        w = make_worker(cfg, reader)
        try:
            async with sessions() as s:
                ins, _ = await w.groups_pass(s)
                await s.commit()
        finally:
            await w.stop()
        assert ins == 1
        async with sessions() as s:
            v = (await s.execute(select(Vacancy).where(
                Vacancy.external_id == "tg:cyprusithr/995"))).scalar_one()
            assert v.status == "closed"

    @pytest.mark.asyncio
    async def test_reanchor_jump_once_per_day(self, cfg, sessions):
        """Окно у потолка и пусто → ре-анкор (не чаще раза в сутки):
        прыжок курсора через дыру + догон хвоста; повтор в те же сутки
        поиск верха уже не запускает."""
        async with sessions() as s:
            await repo.kv_set(s, "group_web_cursor:cyprusithr", "1000")
            await s.commit()
        reader = FakeReader()
        reader.find_top_result = 2000
        reader.visible = {1900: post(1900, RU_VACANCY)}
        w = make_worker(cfg, reader)
        w._group_windows["cyprusithr"] = w.GROUP_WEB_MAX_WINDOW
        try:
            async with sessions() as s:
                ins, _ = await w.groups_pass(s)
                await s.commit()
            assert ins == 1
            async with sessions() as s:
                assert await repo.kv_get(
                    s, "group_web_cursor:cyprusithr") == "2000"
            assert reader.calls.count("find_top") == 1
            # второй проход в те же сутки: окна сброшены, но если снова
            # упрётся в потолок — ре-анкор не раньше суток (окно остаётся
            # у потолка — следующий проход снова проверит его целиком)
            w._group_windows["cyprusithr"] = w.GROUP_WEB_MAX_WINDOW
            reader.visible = {}
            async with sessions() as s:
                await w.groups_pass(s)
                await s.commit()
            assert reader.calls.count("find_top") == 1
        finally:
            await w.stop()
        assert w._group_windows["cyprusithr"] == w.GROUP_WEB_MAX_WINDOW

    @pytest.mark.asyncio
    async def test_transient_error_isolated(self, cfg, sessions):
        """Троттлинг t.me (ChannelTransientError) — тихий час: без
        исключений, курсор и окна не тронуты."""
        from app.tg_channels import ChannelTransientError

        async with sessions() as s:
            await repo.kv_set(s, "group_web_cursor:cyprusithr", "1000")
            await s.commit()

        class ExplodingReader(FakeReader):
            async def scan_above(self, cursor, window=None):
                raise ChannelTransientError("HTTP 429")

        w = make_worker(cfg, ExplodingReader())
        try:
            async with sessions() as s:
                assert await w.groups_pass(s) == (0, 0)
                await s.commit()
        finally:
            await w.stop()
        async with sessions() as s:
            assert await repo.kv_get(s, "group_web_cursor:cyprusithr") \
                == "1000"

    @pytest.mark.asyncio
    async def test_no_sources_noop(self, cfg, sessions):
        w = Worker(replace(cfg, group_sources=()), channel_pause=0)
        try:
            async with sessions() as s:
                assert await w.groups_pass(s) == (0, 0)
        finally:
            await w.stop()
        assert w._group_readers == {}


class TestRunOnceStats:
    @pytest.mark.asyncio
    async def test_groups_key_in_pulse(self, cfg, sessions):
        """run_once: вставки чатов идут в stats["groups"] и в пульс KV
        (админ-статистика суммирует channels+hirify+groups)."""
        import json

        reader = FakeReader()
        reader.find_top_result = 500
        reader.visible = {490: post(490, RU_VACANCY)}
        w = make_worker(cfg, reader)
        try:
            stats = await w.run_once()
        finally:
            await w.stop()
        assert stats["groups"] == 1
        assert stats["channels"] == 0
        async with sessions() as s:
            raw = await repo.kv_get(s, "worker_last_stats")
        assert json.loads(raw)["groups"] == 1
