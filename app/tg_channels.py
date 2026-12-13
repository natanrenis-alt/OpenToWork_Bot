"""Чтение публичных ТГ-каналов вакансий через веб-превью t.me/s/<name>.

Порт из проекта А: анонимный GET (без аккаунта и без бота в канале),
HTML разбираем потоковым парсером — посты (id, дата, текст + контакты,
спрятанные в href якорей «Контакт для связи»). curl_cffi с имперсонацией
Chrome — основной транспорт (TLS-отпечаток браузера), httpx — откат.
"""
from __future__ import annotations

import asyncio
import logging
import re
from html.parser import HTMLParser

import httpx

try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession  # type: ignore[import-untyped]

    HAS_CURL_CFFI = True
except Exception:  # noqa: BLE001 - ImportError или битая библиотека
    CurlAsyncSession = None  # type: ignore[assignment,misc]
    HAS_CURL_CFFI = False

log = logging.getLogger("otw.channels")

_CHANNEL_PAGE_URL = "https://t.me/s/{name}"
_EMBED_URL = "https://t.me/{name}/{mid}?embed=1&mode=tme"
_NOT_PUBLIC_MARKERS = ("tgme_page_action", "If you have Telegram")


class ChannelTransientError(Exception):
    """Временный отказ t.me/s (HTTP 429 / 5xx) — троттлинг Telegram.

    v1.2: раньше fetch_posts игнорировал HTTP-статус, страница-заглушка
    парсилась как «пустая», канал набирал fail_count и через 96 таких
    ответов (≈ сутки) отключался сам — здоровый канал под троттлингом
    был неотличим от удалённого. Теперь 429/5xx — «тихий час»: канал
    пропускается в этом проходе, счётчик смерти не растёт."""

# Слова-признаки якоря, по которым href считаем контактом вакансии
_CONTACT_ANCHOR_RE = re.compile(
    r"(контакт|связ|отклик|резюме|написать|писать|в\s*лс|личк|hr\b"
    r"|contact|apply|dm\b|cv\b|resume|message)",
    re.IGNORECASE,
)
# Ссылка на юзера: t.me/<username> БЕЗ хвоста пути
_TG_USER_LINK_RE = re.compile(
    r"^(?:https?://)?t\.me/([A-Za-z][A-Za-z0-9_]{3,31})/?$", re.IGNORECASE)


class _PostExtractor(HTMLParser):
    """Посты из t.me/s: id (data-post="канал/123"), текст, дата, контакты из href.

    Блок ответа (цитата, tgme_widget_message_reply) не захватывается: у его
    текста класс «tgme_widget_message_text js-message_reply_text», а текст
    поста — «tgme_widget_message_text js-message_text». Классы сравниваем
    по токенам: подстрока раньше включала захват и на reply-тексте, и
    цитата попадала в начало поста (A6).
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.posts: list[dict] = []
        self._id: int | None = None
        self._dt: str = ""
        self._parts: list[str] = []
        self._capture = False
        self._in_anchor = False
        self._post_open = False
        self._channel = ""
        self._anchor_href = ""
        self._anchor_parts: list[str] = []
        self._contact_candidates: list[str] = []
        # блок ответа (цитата): тег элемента и глубина вложенных div внутри
        self._reply_tag = ""
        self._reply_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        a = {k: (v or "") for k, v in attrs}
        cls = a.get("class") or ""
        tokens = set(cls.split())
        if tag == "div" and "tgme_widget_message_wrap" in tokens:
            self._flush()
            self._id = None
            self._dt = ""
            self._parts = []
            self._contact_candidates = []
            self._post_open = True
            self._capture = False
            self._reply_tag = ""
            self._reply_depth = 0
            dp = a.get("data-post") or ""
            if dp:
                mid = dp.partition("/")[2]
                self._id = int(mid) if mid.isdigit() else None
            return
        if not self._post_open:
            return
        data_post = a.get("data-post") or ""
        if "tgme_widget_message_reply" in tokens and not self._reply_tag:
            # цитата-ответ: ничего внутри блока не захватываем
            self._reply_tag = tag
            self._reply_depth = 1
            return
        if self._reply_depth:
            # вложенный тег внутри reply-блока (div с именем автора, текст
            # цитаты и пр.) — только считаем вложенность div
            if tag == "div":
                self._reply_depth += 1
            return
        if tag == "div" and data_post and self._id is None:
            mid = data_post.partition("/")[2]
            self._id = int(mid) if mid.isdigit() else None
            if not self._channel:
                self._channel = data_post.partition("/")[0]
        elif tag == "time" and not self._dt:
            self._dt = a.get("datetime") or ""
        elif tag == "div" and "tgme_widget_message_text" in tokens \
                and "js-message_reply_text" not in tokens:
            self._capture = True
        if self._capture:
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
        if self._reply_depth:
            # закрываем вложенные div reply-блока либо сам блок ответа
            if tag == "div" and self._reply_depth > 1:
                self._reply_depth -= 1
            elif tag == self._reply_tag:
                self._reply_depth = 0
                self._reply_tag = ""
            return
        if self._capture and tag == "div":
            self._capture = False
        if tag == "a":
            self._in_anchor = False
            if self._anchor_href and self._capture:
                self._register_contact(self._anchor_href, "".join(self._anchor_parts))
            self._anchor_href = ""
            self._anchor_parts = []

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
        if username not in self._contact_candidates:
            self._contact_candidates.append(username)

    def _flush(self) -> None:
        if self._id is None:
            return
        text = "".join(self._parts).strip()
        if text and self._contact_candidates:
            low = text.lower()
            for u in self._contact_candidates:
                if (f"@{u}".lower() not in low
                        and f"t.me/{u}".lower() not in low):
                    text += f"\n✉️ Контакт: @{u}"
                    low = text.lower()
        if text:
            self.posts.append({"id": self._id, "created_at": self._dt, "text": text})
        self._id = None
        self._post_open = False
        self._contact_candidates = []

    def close(self) -> None:
        self._flush()
        super().close()


def parse_channel_html(html: str) -> list[dict]:
    """HTML страницы t.me/s/<name> → [{id, created_at, text}]. Никогда не бросает."""
    if not html:
        return []
    try:
        p = _PostExtractor()
        p.feed(html)
        p.close()
        return p.posts
    except Exception:  # noqa: BLE001
        log.exception("Разбор HTML канала сломался — пропускаю страницу")
        return []


class ChannelClient:
    """Анонимный читатель t.me/s: curl_cffi (Chrome) с откатом на httpx."""

    # постов на одной странице веб-превью; меньше — дальше истории нет
    PAGE_FULL = 20

    def __init__(self, timeout: float = 25.0) -> None:
        self.timeout = timeout
        self._curl = None
        self._httpx: httpx.AsyncClient | None = None

    async def open(self) -> None:
        if self._curl is not None or self._httpx is not None:
            return
        if HAS_CURL_CFFI:
            try:
                self._curl = CurlAsyncSession(impersonate="chrome",
                                              timeout=self.timeout)
                log.info("Каналы читаем через curl_cffi/chrome")
                return
            except Exception as e:  # noqa: BLE001
                log.warning("curl_cffi не поднялся (%s) — каналы читаем httpx", e)
        self._httpx = httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/131.0.0.0 Safari/537.36"},
        )
        log.info("Каналы читаем через httpx")

    async def close(self) -> None:
        if self._curl is not None:
            await self._curl.close()
            self._curl = None
        if self._httpx is not None:
            await self._httpx.aclose()
            self._httpx = None

    async def fetch_page(self, name: str,
                         before: int | None = None) -> tuple[str, int, str]:
        """(html, статус, финальный URL) страницы веб-превью канала.

        before — пагинация «?before=<id>»: посты старше указанного.
        v1.2: HTTP 429/5xx — ChannelTransientError (троттлинг Telegram
        больше не считается «пустой страницей» и не убивает канал)."""
        await self.open()
        url = _CHANNEL_PAGE_URL.format(name=name)
        if before is not None:
            url += f"?before={before}"
        if self._curl is not None:
            r = await self._curl.get(url, headers={"Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"})
            status, text, final = r.status_code, r.text, str(r.url)
        else:
            assert self._httpx is not None
            r = await self._httpx.get(url)
            status, text, final = r.status_code, r.text, str(r.url)
        if status == 429 or 500 <= status < 600:
            raise ChannelTransientError(f"HTTP {status} от t.me/s/{name}")
        return text, status, final

    async def fetch_embed(self, name: str, message_id: int) -> str:
        """HTML embed-виджета одного сообщения (v2.6 T3).

        t.me/s не отдаёт историю супергрупп (чат ≠ канал), но виджет
        поста https://t.me/<name>/<id>?embed=1&mode=tme отдаёт: data-post,
        дату и полный текст — анонимно, без бота в чате. Страница
        «пост не найден» (сообщение удалено/служебное/не существует)
        отвечает тем же 200, но без data-post — различает парсер
        app/tg_groups.parse_embed_html.

        429/5xx — ChannelTransientError: троттлинг, а не «поста нет»."""
        await self.open()
        url = _EMBED_URL.format(name=name, mid=message_id)
        if self._curl is not None:
            r = await self._curl.get(url, headers={"Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"})
            status, text = r.status_code, r.text
        else:
            assert self._httpx is not None
            r = await self._httpx.get(url)
            status, text = r.status_code, r.text
        if status == 429 or 500 <= status < 600:
            raise ChannelTransientError(
                f"HTTP {status} от t.me/{name}/{message_id}")
        return text

    async def fetch_posts(self, name: str, *, before: int | None = None,
                          max_pages: int = 1,
                          page_pause: float = 1.5) -> list[dict]:
        """Посты публичного канала, догоняя историю пагинацией ?before=.

        v1.2: раньше читалась одна страница (~20 постов) — на живых каналах
        и после простоя воркера всё, что не влезло, терялось навсегда.
        Теперь: идём страницами назад, пока не дойдём до курсора `before`,
        не кончится история (неполная страница) или не исчерпаем max_pages
        (потолок за проход — не молотим t.me). Дубли по id отбрасываются,
        результат — в порядке возрастания id.

        `before` — ТОЛЬКО критерий остановки пагинации. Фильтрация по
        курсору — ответственность вызывающего: v1.3 возвращает ВСЕ
        собранные посты, включая не новее курсора. Раньше тихий канал
        (нет постов новее курсора) схлопывался в [], воркер считал это
        «пустой страницей», канал набирал 96 «неудач» и отключался сам.

        Транзиентный отказ (429/5xx): на первой странице — наверх (канал
        пропускается целиком без штрафа), на следующих — прекращаем догон
        и возвращаем уже собранное.
        """
        collected: dict[int, dict] = {}
        oldest: int | None = None
        for page in range(max(1, max_pages)):
            try:
                html, _status, _url = await self.fetch_page(
                    name, before=oldest if page else None)
            except ChannelTransientError:
                if page == 0:
                    raise  # первая страница: канал пропускается целиком
                log.warning("Канал %s: троттлинг на странице %d — "
                            "возвращаю собранное", name, page + 1)
                break
            posts = parse_channel_html(html)
            if not posts:
                if page:
                    hint = ""
                    if any(m in html for m in _NOT_PUBLIC_MARKERS):
                        hint = " (канал не публичный/не существует?)"
                    elif not html.strip():
                        hint = " (пустой ответ)"
                    log.warning("Канал %s: страница %d без постов%s",
                                name, page + 1, hint)
                break
            for p in posts:
                collected.setdefault(p["id"], p)
            oldest = min(p["id"] for p in posts)
            if before is not None and oldest <= before:
                break  # дошли до курсора — новее в истории не ищем
            if len(posts) < self.PAGE_FULL:
                break  # неполная страница — история кончилась
            if page + 1 < max_pages and page_pause:
                await asyncio.sleep(page_pause)  # пауза между страницами
        out = [collected[k] for k in sorted(collected)]
        if before is not None and oldest is not None and oldest > before:
            # v1.3: потолок страниц сработал раньше курсора — между самым
            # старым собранным постом и курсором могли остаться не
            # прочитанные посты (не ошибка канала, воркер отфильтрует по
            # курсору сам; предупреждение — чтобы заметить потерю)
            log.warning(
                "Канал %s: догон не дошёл до курсора %d (самый старый id %d) "
                "— возможна потеря постов, увеличьте CHANNEL_MAX_PAGES",
                name, before, oldest)
        return out
