"""Чтение публичных супергрупп через embed-виджет поста t.me (v2.6 T3).

Веб-превью t.me/s отдаёт историю только КАНАЛОВ — у супергрупп (чатов)
оно пустое (302 на главную), а добавить бота в чужой чат может только
его админ (CHAT_ADMIN_REQUIRED — v2.6 T2 упирался ровно сюда). Единственный
анонимный путь читать чат — виджет одного поста:

    GET https://t.me/<name>/<id>?embed=1&mode=tme
      → HTML: data-post="name/<id>", <time datetime="…">, полный текст.

Нумерация сообщений в супергруппе сквозная: каждое — включая служебные
и удалённые — занимает id. Из-за чисток история — «архипелаг»: острова
уцелевших постов среди тысяч невидимых id (в cyprusithr при живом
декабрьском верхе id ~1.2e5 дыры между кластерами достигают 40 000 id,
а бисекция с 60000 упирается в дыру на 98725). Поэтому читатель не
листает страницы, а ИЩЕТ ВЕРХ плотного региона:

  1) якорная сетка сверху вниз (9М … 1к, потом 512 … 1) — первый
     видимый якорь G задаёт порядок величины чата;
  2) «мост» вверх от G шагом _BRIDGE_GRID с фазовым джиттером: кластер
     шире шага (1000 id) в пределах _BRIDGE_STOP×шаг (150 000 id) над
     якорем будет найден ГАРАНТИРОВАННО, как бы ни легла фаза; дыры
     между кластерами мост пересекает насквозь (промахи не прерывают
     поиск, пока не исчерпан лимит тишины);
  3) свежесть ускоряет: над попаданием не старше _FRESH_TOP_DAYS дней
     тишина всего 30 000 id уже считается «верхом» — хвост эскалирует
     шаг сразу (8000, 32000) и не жжёт бюджет плоской фазой;
  4) бисекция финального шага над последним попаданием — локальная
     верхняя граница (могла попасть в дыру — лечится шагом 5);
  5) верификация: скан окна над границей (дыры ≤ окна перепрыгиваем),
     разгон по кластеру с возвратной бисекцией и гео-прыжки
     (2×окно … 64×окно). Всё пусто — граница и есть верх.

Свежие сообщения всегда получают id выше всех предыдущих, поэтому
дальше воркер просто ходит окном над курсором (worker.main: groups_pass):
окно растёт геометрически на пустых проходах (тихий чат, волна удалений)
и сбрасывается при находке; упершись в потолок — ре-анкор этим же
поиском (раз в сутки, каждый раз с новым джиттером фазы).

Ограничение (честно задокументированное): анонимные пробы видят только
те id, которые запрашивают. Кластер уже́ шага моста (1000 id) либо
дальше 150 000 id над якорем может остаться незамеченным — суточные
ре-анкоры с разными фазами вылавливают его за дни (джиттер меняет сетку
каждый раз). Для живых чатов (сотни id в день, как cyprusithr) свежий
кластер всегда шире шага моста и ближе лимита — находится первым же
проходом.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Callable

from app.tg_channels import (
    _CONTACT_ANCHOR_RE,  # noqa: SLF001 — общие регэкспы контактов
    _TG_USER_LINK_RE,    # noqa: SLF001 — одного источника с каналами
    ChannelClient,
)

log = logging.getLogger("otw.groups_web")

# Якорная сетка: 9М…1М, 900к…100к, 90к…10к, 9к…1к (9 точек на порядок),
# затем малые 512…1 — останавливаемся на ПЕРВОМ видимом (сверху вниз),
# т.е. сразу берём самый высокий якорь порядка величины чата.
_ANCHORS: tuple[int, ...] = tuple(
    [10 ** (3 + e) * m for e in (3, 2, 1, 0)
     for m in (9, 8, 7, 6, 5, 4, 3, 2, 1)]
    + [512, 256, 128, 64, 32, 16, 8, 4, 2, 1])

_BRIDGE_GRID = 1000       # шаг моста: кластер ≥1000 id не проскочит
_BRIDGE_STOP = 150        # промахов плоской фазы (150 000 id) — тишина,
                          # которую дальше мост не пересекает
_BRIDGE_FRESH_STOP = 30   # над свежим попаданием: 30 000 id тишины = верх
_BRIDGE_TIERS = ((8000, 12), (32000, 8))  # эскалация шага в глубокой тишине
_FRESH_TOP_DAYS = 30      # попадание младше N дней — «свежее»
_TOP_MAX_PROBES = 400     # бюджет запросов на один поиск верха
_TOP_HOPS = (2, 4, 8, 16, 32, 64)  # гео-прыжки верификации (× окно)

_DT_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2}):(\d{2})"
    r"(?:\.\d+)?([+-]\d{2}:?\d{2}|Z)?$")


def _parse_dt(raw: str) -> datetime | None:
    """ISO-дата виджета (с TZ или без) → aware datetime; None — не дата."""
    m = _DT_RE.match((raw or "").strip())
    if not m:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
    tz = m.group(7)
    try:
        dt = datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None
    if tz and tz != "Z":
        tz = tz.replace(":", "")
        sign = 1 if tz[0] == "+" else -1
        try:
            delta = timedelta(hours=int(tz[1:3]), minutes=int(tz[3:5]))
        except ValueError:
            delta = timedelta(0)
        dt = dt.replace(tzinfo=timezone(delta * sign))
    else:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class _EmbedExtractor(HTMLParser):
    """Пост из embed-виджета: id (data-post="чат/123"), дата, текст.

    Разметка та же, что на канальных страницах t.me/s: текст — div с
    классами tgme_widget_message_text js-message_text (reply-цитата с
    js-message_reply_text не захватывается), <br> — перевод строки,
    контакты — якоря с t.me/<username>. Служебное сообщение (без текста)
    даёт пустой text при валидном id — курсор через него проходит."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.id: int | None = None
        self.created_at: str = ""
        self.text: str = ""
        self.contacts: list[str] = []
        self._capture = False
        self._in_anchor = False
        self._anchor_href = ""
        self._anchor_parts: list[str] = []
        self._parts: list[str] = []
        self._channel = ""

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        tokens = set((a.get("class") or "").split())
        dp = a.get("data-post") or ""
        if dp and self.id is None:
            chat, _, mid = dp.partition("/")
            if mid.isdigit():
                self._channel = chat
                self.id = int(mid)
        if tag == "time" and not self.created_at:
            self.created_at = a.get("datetime") or ""
        if (tag == "div" and "tgme_widget_message_text" in tokens
                and "js-message_reply_text" not in tokens):
            self._capture = True
            return
        if not self._capture:
            return
        if tag == "br":
            self._parts.append("\n")
        elif tag == "img":
            alt = a.get("alt") or ""
            if alt:
                self._parts.append(alt)
                if self._in_anchor:
                    self._anchor_parts.append(alt)
        elif tag == "a":
            self._in_anchor = True
            if not self._anchor_href:
                self._anchor_href = a.get("href") or ""
                self._anchor_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._in_anchor = False
            if self._anchor_href and self._capture:
                self._register_contact(self._anchor_href,
                                       "".join(self._anchor_parts))
            self._anchor_href = ""
            self._anchor_parts = []
        elif tag == "div" and self._capture:
            self._capture = False

    def handle_data(self, data: str) -> None:
        if self._capture and data:
            self._parts.append(data)
            if self._in_anchor:
                self._anchor_parts.append(data)

    def _register_contact(self, href: str, anchor_text: str) -> None:
        m = _TG_USER_LINK_RE.match((href or "").strip())
        if not m:
            return
        username = m.group(1)
        low = (anchor_text or "").strip().lower()
        if username.lower() == self._channel.lower():
            return
        if not (_CONTACT_ANCHOR_RE.search(low)
                or username.lower() in low
                or f"@{username}".lower() in low):
            return
        if username not in self.contacts:
            self.contacts.append(username)

    def close(self) -> None:
        super().close()
        self.text = "".join(self._parts).strip()


def parse_embed_html(html: str, name: str = "") -> dict | None:
    """HTML embed-виджета → {id, text, created_at} | None.

    None — «пост не найден» (страница без data-post: сообщение удалено,
    служебное или не существует) или сломанный HTML. Никогда не бросает."""
    if not html:
        return None
    try:
        p = _EmbedExtractor()
        p.feed(html)
        p.close()
    except Exception:  # noqa: BLE001
        log.exception("Разбор embed-виджета сломался — пропускаю")
        return None
    if p.id is None:
        return None
    text = p.text
    if text and p.contacts:
        low = text.lower()
        for u in p.contacts:
            if (f"@{u}".lower() not in low
                    and f"t.me/{u}".lower() not in low):
                text += f"\n✉️ Контакт: @{u}"
                low = text.lower()
    return {"id": p.id, "text": text, "created_at": p.created_at}


class GroupWebReader:
    """Анонимный читатель супергруппы embed-виджетами постов (v2.6 T3).

    Транспорт — общий с каналами ChannelClient (curl_cffi/httpx,
    ChannelTransientError на 429/5xx); pause — минимальный интервал
    между запросами к t.me; on_request — пульс для /health на длинном
    поиске верха (вызывается ДО каждого запроса)."""

    def __init__(self, client: ChannelClient, name: str, *,
                 pause: float = 0.6, window: int = 25,
                 on_request: Callable[[], None] | None = None) -> None:
        self.client = client
        self.name = name
        self.pause = max(0.0, float(pause))
        self.window = max(5, int(window))
        self.on_request = on_request
        self._last_ts = 0.0

    # ------------------------------------------------------------ базовое

    async def fetch_message(self, mid: int) -> dict | None:
        """Один пост по id (с троттлингом между запросами).

        None — поста нет (удалён/служебный не рендерится/за пределами
        истории). ChannelTransientError (429/5xx) — наверх, вызывающий
        решает, что с этим делать."""
        if self.on_request is not None:
            self.on_request()
        if self.pause:
            wait = self.pause - (time.monotonic() - self._last_ts)
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_ts = time.monotonic()
        html = await self.client.fetch_embed(self.name, mid)
        return parse_embed_html(html, self.name)

    async def scan_above(self, cursor: int,
                         window: int | None = None) -> tuple[list[dict], int]:
        """Посты в (cursor, cursor+window] по возрастанию id.

        Возвращает (посты, максимальный найденный id; cursor — если
        пусто). Окно — сколько id проверить за проход."""
        w = max(5, int(window or self.window))
        posts: list[dict] = []
        for mid in range(cursor + 1, cursor + 1 + w):
            m = await self.fetch_message(mid)
            if m:
                posts.append(m)
        return posts, (max(p["id"] for p in posts) if posts else cursor)

    # ------------------------------------------------------- поиск верха

    async def find_top(self, jitter: int | None = None) -> int:
        """Верхний id плотного региона сообщений; 0 — чат пуст/недоступен.

        Архипелаг-поиск из docstring модуля: якорная сетка → мост с
        эскалацией и учётом свежести → бисекция → верификация. Бюджет
        _TOP_MAX_PROBES; исчерпан — лучший найденный (окно воркера всё
        равно идёт вверх от курсора и доро́бит пропущенное).

        jitter (0..999) — сдвиг фазы сетки моста: None → случайный
        (суточные ре-анкоры с разными фазами вылавливают узкие
        кластеры); тесты задают детерминированно."""
        probes = 0

        async def probe(mid: int) -> dict | None:
            nonlocal probes
            probes += 1
            return await self.fetch_message(mid)

        # 1) якорная сетка сверху вниз — первый видимый
        anchor = 0
        for mid in _ANCHORS:
            if probes >= _TOP_MAX_PROBES:
                break
            if await probe(mid):
                anchor = mid
                break
        if not anchor:
            return 0

        # 2) мост вверх от якоря: плоская фаза шагом _BRIDGE_GRID
        #    (гарантирует кластеры ≥1000 id в пределах 150 000 id),
        #    в глубокой тишине — эскалация шага; попадание возвращает
        #    плоскую фазу. Свежесть попадания (≤30 дней) сокращает
        #    «доказательство тишины» над ним с 150 000 до 30 000 id.
        if jitter is None:
            jitter = random.randrange(_BRIDGE_GRID)
        now = datetime.now(timezone.utc)
        fresh_border = now - timedelta(days=_FRESH_TOP_DAYS)
        last = anchor
        first_miss = 0
        fresh_top = False
        tier = -1         # -1 = плоская фаза моста; 0.. = эскалация
        misses = 0
        p = anchor + _BRIDGE_GRID + int(jitter)
        while probes < _TOP_MAX_PROBES:
            m = await probe(p)
            if m is not None:
                last = p
                misses = 0
                first_miss = 0
                tier = -1
                dt = _parse_dt(m.get("created_at", ""))
                fresh_top = dt is not None and dt >= fresh_border
                p += _BRIDGE_GRID
                continue
            misses += 1
            if not first_miss:
                first_miss = p
            if tier < 0:
                stop = _BRIDGE_FRESH_STOP if fresh_top else _BRIDGE_STOP
                if misses >= stop:
                    tier = 0
                    misses = 0
                    p += _BRIDGE_TIERS[0][0] - _BRIDGE_GRID
                    continue
                p += _BRIDGE_GRID
            else:
                spacing, stop = _BRIDGE_TIERS[tier]
                if misses >= stop:
                    tier += 1
                    misses = 0
                    if tier >= len(_BRIDGE_TIERS):
                        break   # 150к + 96к + 256к тишины — выше пусто
                    nxt = _BRIDGE_TIERS[tier][0]
                    p += nxt - spacing
                    continue
                p += spacing

        # 3) бисекция финального шага [last, first_miss)
        top = last
        if first_miss and first_miss - last > 1:
            lo, hi = last, first_miss
            while hi - lo > 1 and probes < _TOP_MAX_PROBES:
                mid = (lo + hi) // 2
                if await probe(mid):
                    lo = mid
                else:
                    hi = mid
            top = lo

        # 4) верификация: дыры ≤ окна — сканом; шире — разгон по
        #    кластеру с возвратной бисекцией и гео-прыжками
        k = self.window
        while probes < _TOP_MAX_PROBES:
            posts = []
            for mid in range(top + 1, top + 1 + k):
                if probes >= _TOP_MAX_PROBES:
                    break
                m = await probe(mid)
                if m:
                    posts.append(m)
            if posts:
                top = max(p["id"] for p in posts)
                continue
            # окно пусто — разгон по кластеру (двойной шаг до промаха)
            step = k
            cur = top
            while probes < _TOP_MAX_PROBES:
                m = await probe(cur + step)
                if not m:
                    break
                cur += step
                step *= 2
            if cur > top:
                lo, hi = cur, cur + step
                while hi - lo > 1 and probes < _TOP_MAX_PROBES:
                    mid = (lo + hi) // 2
                    if await probe(mid):
                        lo = mid
                    else:
                        hi = mid
                top = lo
                continue
            # кластер кончился — гео-прыжки выше (мёртвая зона/тишина)
            hopped = False
            for mult in _TOP_HOPS:
                if probes >= _TOP_MAX_PROBES:
                    break
                m = await probe(top + k * mult)
                if m:
                    top = m["id"]
                    hopped = True
                    break
            if not hopped:
                return top  # над top пусто — это верх
        return top
