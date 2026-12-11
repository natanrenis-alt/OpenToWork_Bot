"""v2.1 T6: валидация конфигурации при старте.

Config.validate() возвращает список человекочитаемых ошибок (пустой —
всё ок); ошибки накапливаются, а не обрываются на первой. Точки входа
(app.runner.main, worker.main.main) после load_config + setup_logging
печатают весь список одним SystemExit. Значения в тестах ставятся
monkeypatch.setenv + Config() — как в бою: из окружения.
"""
import pytest

from app.config import Config

# ключи, которые читает validate: чистим в автouse-фикстуре, чтобы
# «дефолтный Config()» видел настоящие дефолты, а не локальный .env
VALIDATE_KEYS = (
    "DIGEST_HOUR_MSK", "WEEKLY_WEEKDAY", "WORKER_INTERVAL_MIN",
    "INSTANT_TICK_SEC", "INSTANT_MAX_PER_TICK", "INSTANT_MAX_PER_DAY",
    "VACANCY_TTL_DAYS", "VACANCY_EXPIRY_WARN_DAYS", "VACANCY_LANGS",
    "AUTO_TRUST_MIN_DECIDED", "AUTO_TRUST_DAYS", "AUTO_TRUST_MIN_RATE",
    "DB_POOL_SIZE", "DB_MAX_OVERFLOW", "CV_MAX_MB", "THROTTLE_EVENTS",
    "THROTTLE_WINDOW_SEC", "SEND_DELAY", "BROADCAST_DELAY", "LOG_LEVEL",
)

# (переменные окружения, ожидаемый фрагмент ошибки)
RULE_CASES = [
    ({"DIGEST_HOUR_MSK": "24"}, "DIGEST_HOUR_MSK=24"),
    ({"DIGEST_HOUR_MSK": "-1"}, "DIGEST_HOUR_MSK=-1"),
    ({"WEEKLY_WEEKDAY": "7"}, "WEEKLY_WEEKDAY=7"),
    ({"WORKER_INTERVAL_MIN": "0"}, "WORKER_INTERVAL_MIN=0"),
    ({"INSTANT_TICK_SEC": "4"}, "INSTANT_TICK_SEC=4"),
    ({"INSTANT_MAX_PER_TICK": "0"}, "INSTANT_MAX_PER_TICK=0"),
    # дневной лимит меньше лимита тика (тик 3, день 1)
    ({"INSTANT_MAX_PER_DAY": "1"}, "INSTANT_MAX_PER_DAY=1"),
    ({"VACANCY_TTL_DAYS": "0"}, "VACANCY_TTL_DAYS=0"),
    # warn-дни не меньше TTL (21 == 21)
    ({"VACANCY_EXPIRY_WARN_DAYS": "21"}, "VACANCY_EXPIRY_WARN_DAYS=21"),
    ({"VACANCY_LANGS": "english"}, "VACANCY_LANGS=english"),
    ({"VACANCY_LANGS": ""}, "VACANCY_LANGS=∅"),
    ({"AUTO_TRUST_MIN_DECIDED": "0"}, "AUTO_TRUST_MIN_DECIDED=0"),
    ({"AUTO_TRUST_DAYS": "0"}, "AUTO_TRUST_DAYS=0"),
    ({"AUTO_TRUST_MIN_RATE": "0"}, "AUTO_TRUST_MIN_RATE=0.0"),
    ({"AUTO_TRUST_MIN_RATE": "1.5"}, "AUTO_TRUST_MIN_RATE=1.5"),
    ({"DB_POOL_SIZE": "0"}, "DB_POOL_SIZE=0"),
    ({"DB_MAX_OVERFLOW": "-1"}, "DB_MAX_OVERFLOW=-1"),
    ({"CV_MAX_MB": "25"}, "CV_MAX_MB=25"),
    ({"CV_MAX_MB": "0"}, "CV_MAX_MB=0"),
    ({"THROTTLE_EVENTS": "-1"}, "THROTTLE_EVENTS=-1"),
    ({"THROTTLE_WINDOW_SEC": "-5"}, "THROTTLE_WINDOW_SEC=-5"),
    ({"SEND_DELAY": "-1"}, "SEND_DELAY=-1.0"),
    ({"BROADCAST_DELAY": "-2"}, "BROADCAST_DELAY=-2.0"),
    ({"LOG_LEVEL": "verbose"}, "LOG_LEVEL='verbose'"),
]


@pytest.fixture(autouse=True)
def _clean_validate_env(monkeypatch):
    """Тесты видят дефолты, а не значения из локального .env/окружения."""
    for key in VALIDATE_KEYS:
        monkeypatch.delenv(key, raising=False)


class TestValidate:
    def test_default_config_is_valid(self):
        assert Config().validate() == []

    @pytest.mark.parametrize(("env", "fragment"), RULE_CASES,
                             ids=[f"rule{i:02d}" for i in range(len(RULE_CASES))])
    def test_rule_violated(self, monkeypatch, env, fragment):
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        errs = Config().validate()
        assert errs and any(fragment in e for e in errs), (fragment, errs)

    def test_errors_accumulate(self, monkeypatch):
        """Две разные ошибки — обе в списке, а не только первая."""
        monkeypatch.setenv("DIGEST_HOUR_MSK", "24")
        monkeypatch.setenv("VACANCY_LANGS", "english")
        errs = Config().validate()
        assert len(errs) >= 2
        assert any("DIGEST_HOUR_MSK=24" in e for e in errs)
        assert any("VACANCY_LANGS=english" in e for e in errs)

    def test_message_is_human_readable(self, monkeypatch):
        """Ошибка содержит имя переменной и её значение — админ чинит без
        чтения кода."""
        monkeypatch.setenv("DIGEST_HOUR_MSK", "99")
        (err,) = Config().validate()
        assert "DIGEST_HOUR_MSK=99" in err and "0–23" in err
