"""Конфигурация OpenToWork (проект X) из переменных окружения.

Переменные читаются один раз при старте сервиса (бот или воркер). Все
значения имеют безопасные дефолты для локальной разработки и тестов:
SQLite в ./data, без токенов (тесты ходят в моки, а не в Telegram).
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

try:  # .env рядом с проектом — удобно для локального запуска
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
except ImportError:  # pragma: no cover - dotenv обязателен в requirements
    pass


def _env(key: str, default: str = "") -> str:
    return (os.getenv(key, default) or "").strip()


def _env_int(key: str, default: int) -> int:
    raw = _env(key)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    raw = _env(key)
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def _env_bool(key: str, default: bool) -> bool:
    raw = _env(key).lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on", "да")


# ---------------------------------------------------------------- каналы

# Стартовый список ТГ-каналов парсинга (проверены живыми 08.12.2026:
# свежие посты, вакансии на русском с прямым контактом). Управляется
# админом на лету: /add_channel, /del_channel — эта строка лишь seed.
SEED_CHANNELS: tuple[str, ...] = (
    # ядро iGaming / гемблинг / беттинг (из проекта А, обкатаны)
    "cpa_people", "opento_igaming", "IT_iGaming", "betting_job",
    "igaming_work", "igcwork", "HRCPAgram", "holder_job_devs",
    "iGamingoffice", "gambling_vacancy", "roi_hunters",
    # крипта / финтех
    "cryptoheadhunter", "fintech_vacancy", "fintech_work", "workingincrypto",
    # широкий IT / удалёнка (добавлены в проекте X)
    "remote_job_ru", "jobs_in_it_remoute", "it_vakansii_jobs",
    "remocate", "r2bwork",
)


def _env_db_url(default: str) -> str:
    """DATABASE_URL с защитой: принимаем только postgres*/sqlite* схемы.

    В некоторых окружениях (CI-песочницы) переменная занята чужим значением
    вроде file:/path — такое игнорируем и сидим на дефолте.
    """
    raw = _env("DATABASE_URL")
    if raw.startswith(("postgres://", "postgresql://", "postgresql+", "sqlite")):
        return raw
    return default


# ---------------------------------------------------------------- группы


def _parse_group_sources(raw: str) -> tuple[str, ...]:
    """'@CyprusIThr, t.me/s/other' → ('cyprusithr', 'other') — имена
    публичных супергрупп-источников в нижнем регистре, без @ и ссылок."""
    out: list[str] = []
    for part in (raw or "").split(","):
        token = part.strip()
        if "t.me/" in token:
            token = token.split("t.me/", 1)[1]
            if token.startswith("s/"):
                token = token[2:]
        token = token.strip().strip("@").strip("/").lower()
        if token and token not in out:
            out.append(token)
    return tuple(out)


@dataclass(frozen=True)
class Config:
    """Все настройки сервиса. frozen — конфиг меняется только рестартом."""

    # --- Telegram ---
    bot_token: str = field(default_factory=lambda: _env("BOT_TOKEN"))
    admin_bot_token: str = field(default_factory=lambda: _env("ADMIN_BOT_TOKEN"))
    # Telegram ID админов (god mode). Дефолта нет: прод без ADMIN_IDS не стартует
    admin_ids: tuple[int, ...] = field(default_factory=lambda: tuple(
        int(x) for x in _env("ADMIN_IDS").replace(",", " ").split()
        if x.strip().isdigit()
    ))

    # --- гейт подписки: канал + чат, без них бот не пускает ---
    gate_channel: str = field(default_factory=lambda: _env("GATE_CHANNEL", "Gambleworkvac"))
    gate_chat: str = field(default_factory=lambda: _env("GATE_CHAT", "gambleworkchat"))
    # v1.9 T5: аварийные рубильники. GATE_ENABLED=false — Gate всегда
    # пропускает (без обращений к Telegram); VERIFY_ENABLED=false — не
    # спрашиваем пример «человек ли ты». Дефолты — прежнее поведение
    gate_enabled: bool = field(default_factory=lambda: _env_bool(
        "GATE_ENABLED", True))
    verify_enabled: bool = field(default_factory=lambda: _env_bool(
        "VERIFY_ENABLED", True))
    # v2.2 T6: рамки верификации: recruiter — пример только перед
    # рекрутерскими действиями (кандидатский онбординг не пугаем;
    # рекрутеров всё равно модерирует админ), all — как раньше, у всех
    verify_scope: str = field(default_factory=lambda: _env(
        "VERIFY_SCOPE", "recruiter"))

    # --- БД: PostgreSQL на Railway (DATABASE_URL), SQLite для локали/тестов ---
    database_url: str = field(default_factory=lambda: _env_db_url(
        "sqlite+aiosqlite:///./data/opentowork.db"))
    # D1: пул соединений. Сессия живёт всё время хендлера, а хендлеры ленты
    # и поиска отправляют карточки с паузами — 5+5 исчерпывается при 15+
    # одновременных пользователях
    db_pool_size: int = field(default_factory=lambda: _env_int("DB_POOL_SIZE", 10))
    db_max_overflow: int = field(default_factory=lambda: _env_int(
        "DB_MAX_OVERFLOW", 20))

    # --- воркер ---
    worker_interval_min: int = field(default_factory=lambda: _env_int("WORKER_INTERVAL_MIN", 15))
    # v2.0 T4: пульс бота (KV bot_heartbeat, раз в минуту) старше N минут —
    # воркер алертит «бот не выходит на связь» (не чаще раза в 6 часов)
    bot_down_min: int = field(default_factory=lambda: _env_int("BOT_DOWN_MIN", 10))
    # v2.0 T6: автодоверие каналов — канал с достаточной историей
    # человеческих решений и высокой долей одобрений публикуется без
    # модерации (если текст чист по скам-маркерам)
    auto_trust_enabled: bool = field(default_factory=lambda: _env_bool(
        "AUTO_TRUST_ENABLED", False))
    auto_trust_min_decided: int = field(default_factory=lambda: _env_int(
        "AUTO_TRUST_MIN_DECIDED", 20))
    auto_trust_min_rate: float = field(default_factory=lambda: _env_float(
        "AUTO_TRUST_MIN_RATE", 0.9))
    auto_trust_days: int = field(default_factory=lambda: _env_int(
        "AUTO_TRUST_DAYS", 30))
    channel_fresh_days: int = field(default_factory=lambda: _env_int("CHANNEL_FRESH_DAYS", 7))
    # v1.2: сколько страниц ?before= догоняем за проход по каналу —
    # одна страница теряла посты живых каналов, без потолка можно
    # наспамить запросами к t.me/s
    channel_max_pages: int = field(default_factory=lambda: _env_int(
        "CHANNEL_MAX_PAGES", 5))
    vacancy_ttl_days: int = field(default_factory=lambda: _env_int("VACANCY_TTL_DAYS", 21))
    hirify_enabled: bool = field(default_factory=lambda: _env_bool("HIRIFY_ENABLED", True))
    # языки вакансий, которые воркер берёт в модерацию (A7): ru, en или ru,en
    vacancy_langs: tuple[str, ...] = field(default_factory=lambda: tuple(
        x.strip().lower() for x in _env("VACANCY_LANGS", "ru,en").replace(",", " ").split()
        if x.strip()))
    # продление вакансий рекрутером (C1)
    vacancy_max_extensions: int = field(default_factory=lambda: _env_int(
        "VACANCY_MAX_EXTENSIONS", 2))
    # v1.8 T9: потолок размера CV (МБ) — байты хранятся BLOB'ом в БД,
    # 15 МБ раздували хранилище и бэкапы Railway; дефолт снижен до 5
    cv_max_mb: int = field(default_factory=lambda: _env_int("CV_MAX_MB", 5))
    vacancy_expiry_warn_days: int = field(default_factory=lambda: _env_int(
        "VACANCY_EXPIRY_WARN_DAYS", 3))

    # --- hirify.me (аккаунт создаёт .github/workflows/hirify_auth.yml) ---
    hirify_email: str = field(default_factory=lambda: _env("HIRIFY_EMAIL"))
    hirify_password: str = field(default_factory=lambda: _env("HIRIFY_PASSWORD"))
    hirify_cookie: str = field(default_factory=lambda: _env("HIRIFY_COOKIE"))
    hirify_feeds: str = field(default_factory=lambda: _env(
        "HIRIFY_FEEDS", "remote,crypto,global"))
    # глубина листинга каталога за проход, 1..3 — анти-скрейпинг политика
    # официального REST API (глубже 3 страниц без узкого фильтра — блок)
    hirify_list_pages: int = field(default_factory=lambda: max(1, min(
        _env_int("HIRIFY_LIST_PAGES", 2), 3)))

    # --- группы-источники (v2.6 T2: бот-участник; v2.6 T3: анонимный embed) ---
    # Имена публичных супергрупп через запятую (без @). ОСНОВНОЙ путь —
    # воркер сам читает чат виджетами постов t.me/<name>/<id>?embed=1
    # (никаких прав не нужно). Опциональный ускоритель — бот-участник
    # (живые апдейты + правки «закрыто»): тогда у бота должен быть
    # выключен privacy-режим (@BotFather → /setprivacy → Disable) ДО
    # добавления админом чата в бот. Вакансии идут общим конвейером
    # с жёсткими фильтрами владельца: только русский, только удалёнка.
    group_sources: tuple[str, ...] = field(default_factory=lambda: _parse_group_sources(
        _env("GROUP_SOURCES", "cyprusithr")))
    # сколько id над курсором проверять виджетами за проход (новые
    # сообщения всегда выше курсора; окно растёт само на пустых проходах)
    group_web_window: int = field(default_factory=lambda: _env_int(
        "GROUP_WEB_WINDOW", 25))
    # сколько id ПОД курсором перепроверять на правку «вакансия закрыта»
    group_web_recheck: int = field(default_factory=lambda: _env_int(
        "GROUP_WEB_RECHECK", 10))
    # догон свежего хвоста при первом проходе/ре-анкоре: сколько id
    # вниз от верха прочитать (0 — только курсор, как у каналов v1.2)
    group_web_backfill: int = field(default_factory=lambda: _env_int(
        "GROUP_WEB_BACKFILL", 150))

    # --- рассылки ---
    moderation_enabled: bool = field(default_factory=lambda: _env_bool("MODERATION_ENABLED", True))
    send_delay: float = field(default_factory=lambda: _env_float("SEND_DELAY", 0.05))
    broadcast_delay: float = field(default_factory=lambda: _env_float("BROADCAST_DELAY", 0.06))
    digest_hour_msk: int = field(default_factory=lambda: _env_int("DIGEST_HOUR_MSK", 10))
    weekly_weekday: int = field(default_factory=lambda: _env_int("WEEKLY_WEEKDAY", 0))  # 0=пн
    digest_page_size: int = field(default_factory=lambda: _env_int("DIGEST_PAGE_SIZE", 10))
    browse_page_size: int = field(default_factory=lambda: _env_int("BROWSE_PAGE_SIZE", 5))
    search_page_size: int = field(default_factory=lambda: _env_int("SEARCH_PAGE_SIZE", 4))

    # --- мгновенная доставка (A3): цикл вместо фан-аута по клику админа ---
    instant_tick_sec: int = field(default_factory=lambda: _env_int("INSTANT_TICK_SEC", 60))
    instant_max_per_tick: int = field(default_factory=lambda: _env_int("INSTANT_MAX_PER_TICK", 3))
    instant_max_per_day: int = field(default_factory=lambda: _env_int("INSTANT_MAX_PER_DAY", 15))

    # --- лимиты рекрутера (C2.1); админ без лимитов ---
    recruiter_max_pending: int = field(default_factory=lambda: _env_int(
        "RECRUITER_MAX_PENDING", 5))
    recruiter_max_per_day: int = field(default_factory=lambda: _env_int(
        "RECRUITER_MAX_PER_DAY", 10))

    # --- антискрейп поиска кандидатов (D5) ---
    search_daily_limit: int = field(default_factory=lambda: _env_int(
        "SEARCH_DAILY_LIMIT", 150))
    # v1.2: CV и видео тратят тот же дневной бюджет очками — иначе лимит
    # считал только карточки, а файлы (там PII: телефоны, почты) качались
    # без ограничений. Повторная выгрузка того же файла тому же рекрутеру
    # в тот же день бесплатна (данные у него уже есть)
    search_cv_cost: int = field(default_factory=lambda: _env_int(
        "SEARCH_CV_COST", 3))
    search_video_cost: int = field(default_factory=lambda: _env_int(
        "SEARCH_VIDEO_COST", 2))
    # верхний потолок выдачи поиска кандидатов (B9)
    search_max_results: int = field(default_factory=lambda: _env_int(
        "SEARCH_MAX_RESULTS", 200))

    # --- уведомления кандидатам о лайках (B2); админ без лимита ---
    resume_like_notify_per_day: int = field(default_factory=lambda: _env_int(
        "RESUME_LIKE_NOTIFY_PER_DAY", 30))

    # --- отклики на вакансии рекрутеров (v1.4); админ без лимита ---
    apply_max_per_day: int = field(default_factory=lambda: _env_int(
        "APPLY_MAX_PER_DAY", 20))

    # --- v2.2 T8: подписки на поисковые запросы (/find) ---
    saved_search_max: int = field(default_factory=lambda: _env_int(
        "SAVED_SEARCH_MAX", 5))

    # --- модерация: нельзя одобрить вакансию без ролей (B11) ---
    mod_require_roles: bool = field(default_factory=lambda: _env_bool(
        "MOD_REQUIRE_ROLES", True))

    # --- антискам (v1.4): эвристика app/scam.py для постов каналов и
    # вакансий рекрутеров (hirify проверяет себя через card.is_scam);
    # порог блокировки — SCAM_BLOCK_SCORE, предупреждение в карточке
    # модерации — SCAM_FLAG_SCORE
    scam_filter_enabled: bool = field(default_factory=lambda: _env_bool(
        "SCAM_FILTER_ENABLED", True))

    # --- антифлуд (T3): скользящее окно на пользователя; 0 в любой из
    # переменных отключает мидлварь. 15 апдейтов за 10 секунд — с запасом
    # больше любой навигации по меню, но флуд обрежет
    throttle_events: int = field(default_factory=lambda: _env_int(
        "THROTTLE_EVENTS", 15))
    throttle_window_sec: int = field(default_factory=lambda: _env_int(
        "THROTTLE_WINDOW_SEC", 10))

    # --- онбординг кандидата (C2): минимум символов в «О себе» ---
    cand_about_min: int = field(default_factory=lambda: _env_int(
        "CAND_ABOUT_MIN", 60))

    # --- прочее ---
    gate_cache_sec: int = field(default_factory=lambda: _env_int("GATE_CACHE_SEC", 300))
    gate_neg_cache_sec: int = field(default_factory=lambda: _env_int("GATE_NEG_CACHE_SEC", 10))
    # репорты: N жалоб от разных людей → вакансия скрывается сама (0 — выкл)
    report_autohide_threshold: int = field(default_factory=lambda: _env_int(
        "REPORT_AUTOHIDE_THRESHOLD", 3))
    # сколько дней помнить external_id вакансий, удалённых по TTL (надгробия)
    tombstone_days: int = field(default_factory=lambda: _env_int("TOMBSTONE_DAYS", 90))
    # hirify: одобрять вакансии с ролями без модерации (C4)
    hirify_auto_approve: bool = field(default_factory=lambda: _env_bool(
        "HIRIFY_AUTO_APPROVE", False))
    # чат модерации (C5): если задан — алерты предложки идут туда, а не
    # первому админу; допустим отрицательный id группы
    moderation_chat_id: int = field(default_factory=lambda: _env_int(
        "MODERATION_CHAT_ID", 0))
    log_level: str = field(default_factory=lambda: _env("LOG_LEVEL", "INFO"))

    @property
    def admin_chat_id(self) -> int:
        """Кому предложка шлёт карточки и алерты: отдельный чат модерации
        (MODERATION_CHAT_ID, например группа) или первый админ."""
        if self.moderation_chat_id:
            return self.moderation_chat_id
        return self.admin_ids[0] if self.admin_ids else 0

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admin_ids

    def validate(self) -> list[str]:
        """v2.1 T6: список человекочитаемых ошибок конфигурации.

        Пустой список — всё ок. Ошибки накапливаются, а не обрываются на
        первой: точка входа печатает весь список одним SystemExit на
        старте, а не падает потом в бою на первом ненастроенном значении.
        Границы правил — из практики деплоев (T6): часы/дни — диапазоны
        значений, лимиты — физические минимумы (CV 1–20 МБ — потолок
        скачивания файлов Bot API, INSTANT_TICK >= 5 c — не раньше, чем
        раз в 5 секунд, и т.п.).
        """
        errs: list[str] = []
        if not 0 <= self.digest_hour_msk <= 23:
            errs.append(f"DIGEST_HOUR_MSK={self.digest_hour_msk}: час дайджеста 0–23")
        if not 0 <= self.weekly_weekday <= 6:
            errs.append(f"WEEKLY_WEEKDAY={self.weekly_weekday}: день недели 0–6 (0=пн)")
        if self.worker_interval_min < 1:
            errs.append(f"WORKER_INTERVAL_MIN={self.worker_interval_min}: >= 1")
        if self.instant_tick_sec < 5:
            errs.append(f"INSTANT_TICK_SEC={self.instant_tick_sec}: >= 5 секунд")
        if self.instant_max_per_tick < 1:
            errs.append(f"INSTANT_MAX_PER_TICK={self.instant_max_per_tick}: >= 1")
        if self.instant_max_per_day < self.instant_max_per_tick:
            errs.append(
                f"INSTANT_MAX_PER_DAY={self.instant_max_per_day}: не меньше "
                f"INSTANT_MAX_PER_TICK={self.instant_max_per_tick}")
        if self.vacancy_ttl_days < 1:
            errs.append(f"VACANCY_TTL_DAYS={self.vacancy_ttl_days}: >= 1")
        if not 0 <= self.vacancy_expiry_warn_days < self.vacancy_ttl_days:
            errs.append(
                f"VACANCY_EXPIRY_WARN_DAYS={self.vacancy_expiry_warn_days}: "
                f"0..{max(self.vacancy_ttl_days - 1, 0)} — меньше VACANCY_TTL_DAYS")
        if not self.vacancy_langs or not set(self.vacancy_langs) <= {"ru", "en"}:
            errs.append(
                f"VACANCY_LANGS={','.join(self.vacancy_langs) or '∅'}: "
                "непустое подмножество ru,en")
        if self.auto_trust_min_decided < 1:
            errs.append(f"AUTO_TRUST_MIN_DECIDED={self.auto_trust_min_decided}: >= 1")
        if self.auto_trust_days < 1:
            errs.append(f"AUTO_TRUST_DAYS={self.auto_trust_days}: >= 1")
        if not 0 < self.auto_trust_min_rate <= 1:
            errs.append(f"AUTO_TRUST_MIN_RATE={self.auto_trust_min_rate}: доля 0–1")
        if self.db_pool_size < 1:
            errs.append(f"DB_POOL_SIZE={self.db_pool_size}: >= 1")
        if self.db_max_overflow < 0:
            errs.append(f"DB_MAX_OVERFLOW={self.db_max_overflow}: >= 0")
        if not 1 <= self.cv_max_mb <= 20:
            errs.append(f"CV_MAX_MB={self.cv_max_mb}: 1–20 МБ (потолок Bot API)")
        if self.throttle_events < 0:
            errs.append(f"THROTTLE_EVENTS={self.throttle_events}: >= 0")
        if self.throttle_window_sec < 0:
            errs.append(f"THROTTLE_WINDOW_SEC={self.throttle_window_sec}: >= 0")
        if self.send_delay < 0:
            errs.append(f"SEND_DELAY={self.send_delay}: >= 0")
        if self.broadcast_delay < 0:
            errs.append(f"BROADCAST_DELAY={self.broadcast_delay}: >= 0")
        if self.log_level.upper() not in _LOG_LEVELS:
            errs.append(
                f"LOG_LEVEL={self.log_level!r}: DEBUG|INFO|WARNING|ERROR|CRITICAL")
        # v2.2 T6: рамки верификации
        if self.verify_scope not in ("recruiter", "all"):
            errs.append(f"VERIFY_SCOPE={self.verify_scope!r}: recruiter|all")
        # v2.2 T8: подписки на поисковые запросы
        if not 1 <= self.saved_search_max <= 20:
            errs.append(f"SAVED_SEARCH_MAX={self.saved_search_max}: 1–20")
        # v2.6 T3: параметры анонимного чтения чатов виджетами
        if not 5 <= self.group_web_window <= 500:
            errs.append(f"GROUP_WEB_WINDOW={self.group_web_window}: 5–500")
        if self.group_web_recheck < 0:
            errs.append(f"GROUP_WEB_RECHECK={self.group_web_recheck}: >= 0")
        if not 0 <= self.group_web_backfill <= 2000:
            errs.append(f"GROUP_WEB_BACKFILL={self.group_web_backfill}: 0–2000")
        return errs


# v2.1 T2: допустимые имена уровней логирования (setup_logging, Config.validate)
_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})

log = logging.getLogger("otw.config")


def setup_logging(level_name: str) -> None:
    """v2.1 T2: применить LOG_LEVEL к корневому логгеру.

    Раньше обе точки входа (app.runner и worker.main) звали
    basicConfig(level=INFO): переменная LOG_LEVEL читалась в конфиг,
    но на уровень логов не влияла. Здесь — единая настройка для обоих
    сервисов: формат ставим basicConfig'ом только если у root ещё нет
    handlers, уровень — всегда setLevel. force=True не используем: он
    срывает handler, добавленный pytest'ом, и ломает caplog.
    """
    level = getattr(logging, (level_name or "").upper(), None)
    if not isinstance(level, int):
        level = logging.INFO
    if not logging.getLogger().handlers:
        logging.basicConfig(
            format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger().setLevel(level)
    if (level_name or "").upper() not in _LOG_LEVELS:
        log.warning("Неизвестный LOG_LEVEL=%r — использую INFO", level_name)


def load_config() -> Config:
    return Config()
