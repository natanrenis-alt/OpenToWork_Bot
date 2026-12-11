"""v2.2 T2: CI smoke не должен использовать боевые токены.

Два процесса с одним токеном одновременно делают getUpdates — боевой
бот получает конфликт 409. Smoke-воркфлоу берёт отдельные секреты
SMOKE_BOT_TOKEN / SMOKE_ADMIN_BOT_TOKEN и первым шагом падает с
подсказкой, если хоть один пуст.
"""
from pathlib import Path

import yaml

WF = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "smoke.yml"


def _wf() -> dict:
    return yaml.safe_load(WF.read_text(encoding="utf-8"))


def test_no_production_token_secrets():
    """BOT_TOKEN/ADMIN_BOT_TOKEN в env шагов ссылаются только на smoke-секреты."""
    wf = _wf()
    steps = wf["jobs"]["boot"]["steps"]
    envs = [s.get("env", {}) for s in steps if s.get("env")]
    flat = "\n".join(str(e) for e in envs)
    assert "secrets.SMOKE_BOT_TOKEN" in flat
    assert "secrets.SMOKE_ADMIN_BOT_TOKEN" in flat
    # боевых секретов в smoke больше нет
    assert "secrets.BOT_TOKEN" not in flat
    assert "secrets.ADMIN_BOT_TOKEN" not in flat


def test_secret_check_is_first_step():
    """Первый шаг после checkout/setup-python — проверка секретов, до
    установки зависимостей и запуска процессов."""
    wf = _wf()
    steps = wf["jobs"]["boot"]["steps"]
    named = [s for s in steps if "name" in s]
    first = named[0]
    assert "секрет" in first["name"].lower() or "секрет" in first["name"]
    # сам шаг выполняется ДО run: bash scripts/smoke_boot.sh
    run_step = next(s for s in steps
                    if "smoke_boot" in str(s.get("run", "")))
    assert steps.index(first) < steps.index(run_step)


def test_empty_secret_fails_with_hint():
    """Скрипт проверки: пустой секрет → подсказка и exit 1."""
    wf = _wf()
    steps = wf["jobs"]["boot"]["steps"]
    check = next(s for s in steps if "секрет" in s.get("name", "").lower()
                 or "Секрет" in s.get("name", ""))
    run = check["run"]
    assert "exit 1" in run
    assert "SMOKE_BOT_TOKEN" in run and "SMOKE_ADMIN_BOT_TOKEN" in run
    assert "НЕ боевых" in run


def test_hint_message_matches_spec():
    """Текст подсказки — дословно по ТЗ."""
    wf = _wf()
    steps = wf["jobs"]["boot"]["steps"]
    check = next(s for s in steps if "секрет" in s.get("name", "").lower()
                 or "Секрет" in s.get("name", ""))
    assert ("Задайте SMOKE_BOT_TOKEN и SMOKE_ADMIN_BOT_TOKEN — "
            "отдельных тестовых ботов, НЕ боевых") in check["run"]
