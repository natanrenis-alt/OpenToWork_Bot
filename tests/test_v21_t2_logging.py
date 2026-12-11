"""v2.1 T2: LOG_LEVEL реально работает.

Обе точки входа (app.runner.main и worker.main.main) раньше звали
logging.basicConfig(level=INFO): переменная LOG_LEVEL читалась в Config,
но на уровень логов не влияла. Теперь старт вызывает
setup_logging(cfg.log_level): уровень root — из LOG_LEVEL, формат —
basicConfig только при пустом root (force=True не используется — он
ломает caplog), неизвестное имя — INFO с предупреждением в журнал.
"""
import logging

import pytest

from app.config import setup_logging


@pytest.fixture
def orig_root_level():
    """Запоминает исходный уровень (и handlers) root и восстанавливает их:
    setup_logging меняет глобальное состояние логгера."""
    root = logging.getLogger()
    level, handlers = root.level, list(root.handlers)
    yield level
    root.setLevel(level)
    root.handlers[:] = handlers


class TestSetupLogging:
    def test_debug_level(self, orig_root_level):
        setup_logging("debug")
        assert logging.getLogger().level == logging.DEBUG

    def test_bogus_level_is_info_with_warning(self, orig_root_level, caplog):
        with caplog.at_level(logging.WARNING):
            setup_logging("bogus")
            # уровень проверяем ВНУТРИ блока: at_level вернёт прежний
            # уровень root на выходе
            assert logging.getLogger().level == logging.INFO
        # неизвестное значение не молчит: предупреждение в журнале
        assert "Неизвестный LOG_LEVEL='bogus'" in caplog.text

    def test_case_and_default_info(self, orig_root_level):
        setup_logging("WARNING")
        assert logging.getLogger().level == logging.WARNING
        setup_logging("info")
        assert logging.getLogger().level == logging.INFO
