"""v2.2 T1: защита от старого Python.

Обе точки входа (app.runner.main и worker.main.main) на Python < 3.12
падают с SystemExit и внятным сообщением, а не стартуют и не ломаются
посреди бою. На 3.11 не стартуют и тесты проекта (синтаксис 3.12),
поэтому граница проверяется до всего остального.
"""
import asyncio
import inspect
import sys

import pytest

import app.runner
import worker.main


@pytest.mark.parametrize("mod,fn_name", [
    (app.runner, "main"),
    (worker.main, "main"),
])
def test_old_python_rejected(mod, fn_name, monkeypatch):
    """sys.version_info < (3, 12) → SystemExit с подсказкой про Dockerfile."""
    monkeypatch.setattr(sys, "version_info", (3, 11, 9, "final", 0))
    fn = getattr(mod, fn_name)
    coro = fn()
    with pytest.raises(SystemExit) as ei:
        # проверка версии — до любых await, поэтому корутина падает
        # сразу при первом шаге исполнения
        asyncio.run(coro)
    assert "3.12" in str(ei.value)
    assert "Dockerfile" in str(ei.value)


def test_guard_is_first_statement():
    """Проверка версии — первое действие main(): конфиг и токены не читаются
    раньше неё (иначе на старом Python падали бы с непонятной ошибкой)."""
    for mod in (app.runner, worker.main):
        src = inspect.getsource(mod.main)
        lines = [ln.strip() for ln in src.splitlines()]
        # пропускаем сигнатуру def и пустые/комментарийные строки
        body = [ln for ln in lines[1:]
                if ln and not ln.startswith("#")]
        first = body[0]
        assert "sys.version_info" in first and "(3, 12)" in first, (
            f"{mod.__name__}.main: проверка версии не первая: {first!r}")
