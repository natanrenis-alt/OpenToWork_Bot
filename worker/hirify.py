"""Клиент hirify.me для воркера OpenToWork — ОФИЦИАЛЬНЫЙ REST API.

hirify.me закрыл «cookie-эпоху» анонимного скрейпинга (сайт замораживали,
затем открыли публичный REST + платный Agent API — машинерия обкатана в
проде проекта А, порт app/hirify_rest.py оттуда). Что важно для воркера:

  · каталог  GET  /api/vacancies?{фильтры}&page=N — по-прежнему анонимен,
    но за анти-скрейпингом: браузерный TLS-отпечаток (curl_cffi с
    имперсонацией Chrome; чистый httpx блокируется), максимум 3 страницы
    без узкого фильтра, «человеческий» темп между запросами;
  · деталь   GET  /api/vacancies/{slug} — стала ПУБЛИЧНОЙ (cookie больше
    не нужна): text/clear_text с вырезанным %contact_placeholder%;
  · контакты POST /api/vacancies/{slug}/contacts — как раньше: сессия
    (cookie) + X-XSRF-TOKEN (Laravel Sanctum). Вакансии с source=
    'telegram' → access_type=free_vacancy (безлимит); остальные — платные
    попытки, их МЫ НЕ ТРАТИМ (решение владельца): берём только
    telegram-источники. Серверный фильтр каталога contact_types=telegram
    (проверен живьём в проде проекта А) заранее оставляет в листинге
    только бесплатное ведро.

Устаревшие фильтры (remote_type и др.) сервер отклоняет 422 — чистим на
клиенте. Гигиена аккаунта: cookie тратим только на контакты; паузы между
запросами «человеческие»; 403 «No free attempts» запоминаем до конца
суток UTC и в сеть больше не ходим.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, unquote

import httpx

from app.parsing import (
    ParsedVacancy, TGContact, detect_grade, is_allowed_language,
    is_bot_username,
)

try:  # curl_cffi — TLS-отпечаток Chrome против анти-скрейпинга hirify
    from curl_cffi.requests import Session as CurlSyncSession  # type: ignore[import-untyped]

    HAS_CURL_CFFI = True
except ImportError:  # pragma: no cover
    CurlSyncSession = None  # type: ignore[assignment]
    HAS_CURL_CFFI = False

log = logging.getLogger("otw.hirify")

SITE = "https://hirify.me"
API = "https://api.hirify.me"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SALARY_UNITS = {"month": "/мес", "year": "/год", "hour": "/час", "week": "/нед", "day": "/день"}

# анти-скрейпинг hirify: глубже 3 страниц каталога не листаем (спека
# официального API; глубже — ошибка конфигурации)
MAX_LIST_PAGES = 3

# фильтры, которые официальный API объявил устаревшими (422 not accepted)
DEPRECATED_FILTER_KEYS = frozenset({
    "remote_type", "excluded_remote_type", "regions", "excluded_regions",
})

HIRIFY_USERNAMES = {
    "hirify", "hirify_jobs", "hirifybot", "hirify_support_bot",
    "hirify_support", "hirify_global", "hirifyme_bot", "hirify_me",
}


class HirifyError(Exception):
    pass


class HirifySessionExpired(HirifyError):
    """Cookie не принята (401) — нужен refresh (логин по email/password)."""


class HirifyNoFreeContacts(HirifyError):
    """Бесплатные контакты исчерпаны/недоступны — до конца суток не дёргаем."""


def _first(*vals) -> str:
    for v in vals:
        if v is not None:
            s = str(v).strip()
            if s:
                return s
    return ""


def join_names(value: Any) -> str:
    """['remote'] | [{'name':'Middle'}] | 'remote' → строка через запятую."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        parts = []
        for v in value:
            if isinstance(v, dict):
                name = v.get("name") or v.get("title")
                if name:
                    parts.append(str(name))
            elif v is not None and str(v).strip():
                parts.append(str(v))
        return ", ".join(parts)
    return str(value)


def salary_from_api(s: Any) -> str:
    """Зарплата из JSON-API: {min/max, currency, period} → «3 000 – 5 000 USD/мес»."""
    if not isinstance(s, dict):
        return ""
    lo = s.get("min") if s.get("min") is not None else s.get("min_value", s.get("from"))
    hi = s.get("max") if s.get("max") is not None else s.get("max_value", s.get("to"))
    cur = _first(s.get("currency"), s.get("currency_code"))
    unit = _first(s.get("period"), s.get("unit"), s.get("unit_text"))
    try:
        lo_i = int(float(lo)) if lo is not None else None
        hi_i = int(float(hi)) if hi is not None else None
    except (TypeError, ValueError):
        return ""

    def fmt(n: int) -> str:
        return f"{n:,}".replace(",", " ")

    if lo_i and hi_i:
        out = f"{fmt(lo_i)} – {fmt(hi_i)}"
    elif lo_i:
        out = f"от {fmt(lo_i)}"
    elif hi_i:
        out = f"до {fmt(hi_i)}"
    else:
        return ""
    return (out + (f" {cur}" if cur else "") + SALARY_UNITS.get(str(unit), "")).strip()


@dataclass
class Card:
    """Карточка каталога (листинг)."""

    vacancy_id: int
    slug: str = ""
    title: str = ""
    company: str = ""
    tldr: str = ""
    work_format: str = ""
    grades: str = ""
    salary: str = ""
    source: str = ""
    contacts_type: str = ""
    is_scam: bool = False
    created_at: str = ""
    updated_at: str = ""
    raw: dict = field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: dict) -> "Card":
        try:
            vid = int(raw.get("id") or 0)
        except (TypeError, ValueError):
            vid = 0
        return cls(
            vacancy_id=vid,
            slug=str(raw.get("slug") or ""),
            title=str(raw.get("title") or raw.get("original_title") or ""),
            company=str(raw.get("company_title") or ""),
            tldr=str(raw.get("tldr") or ""),
            work_format=join_names(raw.get("work_format")),
            grades=join_names(raw.get("grades")),
            salary=salary_from_api(raw.get("salary")),
            source=str(raw.get("source") or ""),
            contacts_type=join_names(raw.get("contacts_type")),
            is_scam=bool(raw.get("is_scam") or raw.get("is_potential_scam") or False),
            created_at=str(raw.get("created_at") or ""),
            updated_at=str(raw.get("updated_at") or ""),
            raw=raw if isinstance(raw, dict) else {},
        )

    @property
    def public_url(self) -> str:
        return f"{SITE}/jobs/{self.slug}" if self.slug else ""


@dataclass
class ContactsResult:
    contacts: tuple[TGContact, ...] = ()
    access_type: str | None = None
    remaining_attempts: int | None = None
    exhausted: bool = False


_TG_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me)/([a-zA-Z][a-zA-Z0-9_]{2,31})(/[^\s\"'<>]*)?",
    re.IGNORECASE)
_TG_USER_RE = re.compile(r"tg://user\?id=(\d{4,12})")


class HirifyClient:
    """Клиент официального REST API hirify (каталог + детали публичны,
    контакты — с cookie). Все запросы идут через ОДНУ синхронную сессию с
    TLS-отпечатком Chrome (curl_cffi; нет — откат на httpx), асинхронные
    методы оборачивают её в asyncio.to_thread."""

    def __init__(self, cookie: str = "", timeout: float = 30.0,
                 list_pages: int = 2, min_gap: float = 0.6,
                 daily_budget: int = 2000, free_only: bool = True) -> None:
        self.cookie = cookie or ""
        self.timeout = timeout
        self.list_pages = max(1, min(int(list_pages or 2), MAX_LIST_PAGES))
        self.min_gap = min_gap          # «человеческий» разрыв между запросами
        self.daily_budget = max(1, int(daily_budget or 1))
        self.free_only = free_only      # каталог просит только бесплатное ведро
        self._sync = None               # lazy: в конструкторе сети нет
        self._xsrf = ""
        self._last_request_ts = 0.0
        self._last_contacts_ts = 0.0
        self._no_free_until: str = ""   # дата UTC, до которой контакты не трогаем
        # локальный суточный счётчик запросов (UTC-полночь — сброс)
        self._day_key = ""
        self._day_count = 0
        # contact_types=telegram однажды отклонён сервером (422) — больше
        # не отправляем (проверено живьём: параметр рабочий, страховка на
        # случай изменения API)
        self._drop_contact_filter = False

    async def close(self) -> None:
        if self._sync is not None and hasattr(self._sync, "close"):
            try:
                self._sync.close()
            except Exception:  # noqa: BLE001
                pass
        self._sync = None

    # ------------------------------------------------------------ сессия

    def _sync_session(self):
        """Синхронная сессия с TLS-отпечатком Chrome (анти-скрейпинг hirify
        блокирует «голый» httpx с серверных IP — проверено в проде проекта А)."""
        if self._sync is None:
            if HAS_CURL_CFFI:
                self._sync = CurlSyncSession(impersonate="chrome")
            else:  # pragma: no cover — зависит от окружения
                self._sync = httpx.Client(
                    headers={"User-Agent": UA}, timeout=self.timeout,
                    follow_redirects=True)
        return self._sync

    def _clear_jar(self) -> None:
        try:
            jar = getattr(self._sync, "cookies", None)
            if jar is not None and hasattr(jar, "clear"):
                jar.clear()
        except Exception:  # noqa: BLE001
            pass

    def _throttle(self) -> None:
        """Минимальный «человеческий» разрыв между запросами (с джиттером)."""
        if self.min_gap <= 0:
            return
        elapsed = time.monotonic() - self._last_request_ts
        if elapsed < self.min_gap:
            time.sleep(self.min_gap - elapsed + random.uniform(0.05, 0.35))
        self._last_request_ts = time.monotonic()

    def _utc_today(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%d")

    def _check_budget(self) -> None:
        today = self._utc_today()
        if today != self._day_key:
            self._day_key = today
            self._day_count = 0
        if self._day_count >= self.daily_budget:
            raise HirifyError(
                f"локальный суточный бюджет {self.daily_budget} запросов "
                "исчерпан — до UTC-полуночи")

    # ------------------------------------------------------------ транспорт

    def _get_json(self, path: str, params: dict | None = None,
                  with_cookie: bool = False) -> Any:
        """GET → разобранный JSON. Транспорт/5xx — до 3 попыток с бэкоффом.

        curl_cffi-ошибки — наследники OSError, ловим одним кортежем с
        httpx.HTTPError (см. прод проекта А).
        """
        self._check_budget()
        url = f"{API}{path}"
        headers = {"Accept": "application/json, text/plain, */*",
                   "User-Agent": UA,
                   "Referer": SITE + "/", "Sec-Fetch-Site": "same-site"}
        if with_cookie and self.cookie:
            headers["Cookie"] = self.cookie
        for attempt in (0, 1, 2):
            self._throttle()
            try:
                resp = self._sync_session().get(
                    url, params=params or None, headers=headers,
                    timeout=self.timeout)
                self._clear_jar()
            except (httpx.HTTPError, OSError, ValueError) as e:
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise HirifyError(
                    f"транспорт недоступен: {type(e).__name__}") from e
            self._day_count += 1
            status = int(getattr(resp, "status_code", 0) or 0)
            if status == 200:
                try:
                    return resp.json()
                except Exception as e:  # noqa: BLE001 — не JSON
                    raise HirifyError("ответ hirify не является JSON") from e
            if status == 429:
                raise HirifyError("лимит запросов hirify (429) — пауза до "
                                  "следующего прохода")
            if status == 422:
                raise HirifyError("параметры запроса отклонены (422)")
            if status in (404, 410):
                raise HirifyError(f"не найдено ({status})")
            if 500 <= status < 600 and attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise HirifyError(f"hirify вернул HTTP {status}")
        raise HirifyError(f"не удалось выполнить GET {path}")  # pragma: no cover

    @staticmethod
    def _clean_params(params: str) -> dict[str, str]:
        """'work_format=remote&page=2' → словарь без устаревших ключей."""
        out: dict[str, str] = {}
        for k, v in parse_qsl(params or "", keep_blank_values=False):
            if k in DEPRECATED_FILTER_KEYS:
                log.warning("Фильтр %s устарел (422 not accepted) — не отправляю", k)
                continue
            if v:
                out[k] = v
        return out

    # ------------------------------------------------------------ каталог (анонимно)

    async def fetch_catalog(self, params: str, pages: int | None = None) -> list[Card]:
        """Страницы каталога: GET /api/vacancies?{params}&page=N — анонимно.

        free_only=True добавляет серверный фильтр contact_types=telegram
        (только бесплатное ведро контактов): без него страница — «платное
        море» scout, и telegram-вакансии уходят за пределы лимита страниц.
        Анти-скрейпинг: не глубже MAX_LIST_PAGES страниц за проход.
        """
        def _do() -> list[Card]:
            filters = self._clean_params(params)
            if (self.free_only and not self._drop_contact_filter
                    and "contact_types" not in filters):
                filters["contact_types"] = "telegram"
            out: list[Card] = []
            want_pages = max(1, min(int(pages or self.list_pages), MAX_LIST_PAGES))
            page = 1
            while page <= want_pages:
                q = dict(filters)
                q["page"] = page
                try:
                    data = self._get_json("/api/vacancies", params=q)
                except HirifyError as e:
                    if "422" in str(e) and "contact_types" in filters:
                        # серверный фильтр не принят — повторяем ту же
                        # страницу БЕЗ него (страховка на случай смены API)
                        self._drop_contact_filter = True
                        filters.pop("contact_types", None)
                        log.warning("Каталог hirify: фильтр contact_types "
                                    "отклонён — больше не отправляю")
                        continue
                    log.warning("Каталог hirify: страница %d не прочитана: %s",
                                page, e)
                    break
                items = None
                if isinstance(data, dict):
                    items = data.get("data")
                elif isinstance(data, list):  # на всякий случай: голый список
                    items = data
                if not isinstance(items, list):
                    break
                out.extend(Card.from_raw(it) for it in items if isinstance(it, dict))
                if not items:
                    break
                if isinstance(data, dict):
                    # Laravel-пагинатор: дальше идти незачем
                    if not data.get("next_page_url"):
                        break
                    try:
                        if page >= max(1, int(data.get("last_page") or 1)):
                            break
                    except (TypeError, ValueError):
                        pass
                page += 1
                time.sleep(random.uniform(1.2, 2.2))  # «человеческий» темп
            return out

        return await asyncio.to_thread(_do)

    # ------------------------------------------------------------ детали / контакты

    async def fetch_detail(self, slug: str) -> dict:
        """GET /api/vacancies/{slug} — полный текст вакансии (публично,
        cookie не нужна с эпохи официального REST API)."""
        def _do() -> dict:
            data = self._get_json(f"/api/vacancies/{slug}")
            return data if isinstance(data, dict) else {}

        return await asyncio.to_thread(_do)

    async def fetch_contacts(self, slug: str) -> ContactsResult:
        """POST /api/vacancies/{slug}/contacts (cookie + XSRF).

        403 «No free attempts» → запомнили до конца суток и не дёргаем;
        401 → HirifySessionExpired (нужен refresh); 419 → один повтор.
        """
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self._no_free_until == today:
            raise HirifyNoFreeContacts("бесплатные попытки исчер­паны (до сброса в UTC-полночь)")
        self._check_budget()

        def _pace() -> None:
            elapsed = time.monotonic() - self._last_contacts_ts
            if self._last_contacts_ts > 0 and elapsed < 1.5:
                time.sleep(max(0.0, random.uniform(1.0, 1.5) - elapsed))
            self._last_contacts_ts = time.monotonic()

        def _do() -> ContactsResult:
            _pace()
            self._throttle()
            url = f"{API}/api/vacancies/{slug}/contacts"
            headers = self._auth_headers(self.ensure_xsrf())
            sess = self._sync_session()
            resp = sess.post(url, headers=headers, json={}, timeout=self.timeout)
            self._clear_jar()
            if resp.status_code == 419:
                self._xsrf = ""
                headers = self._auth_headers(self.ensure_xsrf())
                resp = sess.post(url, headers=headers, json={}, timeout=self.timeout)
                self._clear_jar()
            self._day_count += 1
            if resp.status_code == 401:
                self._xsrf = ""
                raise HirifySessionExpired(f"contacts {slug}: сессия не принята (401)")
            if resp.status_code == 403:
                body = (resp.text or "")[:200]
                if "No free attempts" in body or "Premium" in body:
                    raise HirifyNoFreeContacts(body)
                raise HirifyError(f"contacts {slug}: 403 {body}")
            if resp.status_code != 200:
                raise HirifyError(f"contacts {slug}: HTTP {resp.status_code}")
            return self._parse_contacts(resp.json())

        return await asyncio.to_thread(_do)

    # ------------------------------------------------------------ XSRF / логин

    def _xsrf_from_cookie(self) -> str:
        for part in self.cookie.split(";"):
            k, _, val = part.strip().partition("=")
            if k == "XSRF-TOKEN":
                return unquote(val)
        return ""

    def ensure_xsrf(self) -> str:
        """XSRF для POST: GET /sanctum/csrf-cookie → 204; фолбэк — разбор cookie."""
        if self._xsrf:
            return self._xsrf
        sess = self._sync_session()
        headers = {"Accept": "application/json, text/plain, */*",
                   "Referer": SITE + "/", "Sec-Fetch-Site": "same-site"}
        if self.cookie:
            headers["Cookie"] = self.cookie
        try:
            resp = sess.get(f"{API}/sanctum/csrf-cookie", headers=headers,
                            timeout=self.timeout)
            self._clear_jar()
            raw = resp.cookies.get("XSRF-TOKEN") if hasattr(resp, "cookies") else ""
            token = unquote(raw) if raw else ""
            if resp.status_code in (200, 204) and token:
                self._xsrf = token
                return token
        except Exception as e:  # noqa: BLE001
            log.debug("sanctum/csrf-cookie не ответил (%s)", e)
        token = self._xsrf_from_cookie()
        if token:
            self._xsrf = token
            return token
        raise HirifyError("XSRF-токен не добыть")

    def _auth_headers(self, xsrf: str) -> dict:
        h = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "X-XSRF-TOKEN": xsrf,
            "Origin": SITE,
            "Referer": SITE + "/",
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    @staticmethod
    def _parse_contacts(data: Any) -> ContactsResult:
        if not isinstance(data, dict):
            return ContactsResult()
        out: list[TGContact] = []
        for c in data.get("contacts") or []:
            if not isinstance(c, dict):
                continue
            kind = str(c.get("type") or "").strip().lower()
            value = str(c.get("value") or "").strip()
            if kind != "telegram" or not value:
                continue  # интересуют только прямые TG-контакты
            # значение: @username | username | t.me/ссылка на пост канала
            m = _TG_LINK_RE.search(value)
            rest = (m.group(2) or "").strip() if m else ""
            username = (m.group(1) if m else value).lstrip("@")
            if username.lower() in HIRIFY_USERNAMES or username.lower() in ("telegram", "admin"):
                continue
            if is_bot_username(username):
                continue  # v1.5: бот не рекрутер — как и в collect_contacts
            if rest:
                out.append(TGContact("channel", f"{username}{rest}",
                                     f"{username}{rest}", f"https://t.me/{username}{rest}", "reveal"))
            else:
                out.append(TGContact("username", username, f"@{username}",
                                     f"https://t.me/{username}", "reveal"))
        access = str(data.get("access_type") or "").strip().lower() or None
        rem = data.get("remaining_attempts")
        try:
            remaining = int(rem) if rem is not None else None
        except (TypeError, ValueError):
            remaining = None
        return ContactsResult(tuple(out), access, remaining)

    # ------------------------------------------------------------ refresh сессии

    async def login(self, email: str, password: str) -> str:
        """POST /auth/login {email, password} → новая cookie-строка.

        sanctum: сперва csrf-cookie, потом сам логин. Cookie нужна теперь
        только контактам — каталог и детали публичны.
        """

        def _do() -> str:
            sess = self._sync_session()
            base = {"User-Agent": UA,
                    "Accept": "application/json, text/plain, */*",
                    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                    "Origin": SITE, "Referer": SITE + "/",
                    "Sec-Fetch-Site": "same-site", "Sec-Fetch-Mode": "cors",
                    "Sec-Fetch-Dest": "empty"}
            r = sess.get(f"{API}/sanctum/csrf-cookie", headers=base, timeout=self.timeout)
            self._clear_jar()
            xsrf = unquote(sess.cookies.get("XSRF-TOKEN", "") or "")
            headers = dict(base)
            if xsrf:
                headers["X-XSRF-TOKEN"] = xsrf
            for body in ({"email": email, "password": password, "remember": True},
                         {"email": email, "password": password}):
                r = sess.post(f"{API}/auth/login", json=body, headers=headers,
                              timeout=self.timeout)
                self._clear_jar()
                if r.status_code in (200, 201):
                    cookie = "; ".join(f"{k}={v}" for k, v in sess.cookies.items())
                    self._clear_jar()
                    return cookie
            raise HirifyError("login не прошёл — проверьте HIRIFY_EMAIL/HIRIFY_PASSWORD")

        cookie = await asyncio.to_thread(_do)
        self.cookie = cookie
        self._xsrf = ""
        return cookie


# ---------------------------------------------------------------- конвейер


def card_to_parsed(card: Card, detail_text: str, contacts: tuple[TGContact, ...]) -> ParsedVacancy:
    """Card + полный текст + контакты → ParsedVacancy (без сетевых вызовов)."""
    desc = detail_text or card.tldr or ""
    return ParsedVacancy(
        source="hirify",
        external_id=f"hirify:{card.vacancy_id}",
        title=card.title[:250],
        company=card.company[:120],
        salary=card.salary[:120],
        work_format=card.work_format[:60],
        employment="",
        grade=detect_grade(desc, card.title),
        location="",
        description=desc,
        skills=[],
        contacts=list(contacts),
        url=card.public_url,
        posted_at_iso=card.created_at or card.updated_at or "",
    )


def is_free_source(card: Card) -> bool:
    """Telegram-источник → контакты бесплатны (free_vacancy); прочие не берём."""
    return card.source == "telegram" and bool(card.slug) and not card.is_scam


def worth_taking(card: Card, *, langs: tuple[str, ...] = ("ru",)) -> bool:
    """Первичный фильтр карточки каталога: не скам, бесплатный источник,
    разрешённый язык (VACANCY_LANGS: пользователям нужны вакансии на
    русском и/или английском — iGaming/крипта в основном англоязычная)."""
    if not is_free_source(card):
        return False
    if langs and not is_allowed_language(f"{card.title} {card.tldr}", langs):
        return False
    return True
