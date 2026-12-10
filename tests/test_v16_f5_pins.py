"""F5: зависимости зафиксированы точно.

Плавающие диапазоны (aiogram>=3.31,<4, curl_cffi<1) ломали деплой:
мажорный релиз мидлстека менял поведение без предупреждения, а
requirements.txt пропускал это на прод при любом редеплое. Теперь все
runtime-зависимости пинятся на ==, и тест не даёт вернуться к диапазонам.
"""
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
# имя пакета == точная версия; допускается extras ([asyncio]) и env-маркеры
_PIN_RE = re.compile(r"^[A-Za-z0-9_.\[\]-]+==[A-Za-z0-9_.!+]+$")


def _lines(name: str) -> list[str]:
    return [
        ln.strip() for ln in (_ROOT / name).read_text().splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]


class TestRequirementsPinned:
    def test_runtime_deps_pinned(self):
        for ln in _lines("requirements.txt"):
            assert _PIN_RE.match(ln), (
                f"requirements.txt: «{ln}» — не точный пин (==). "
                f"Плавающие диапазоны ломают деплой (F5)")

    def test_dev_deps_pinned(self):
        for ln in _lines("requirements-dev.txt"):
            if ln == "-r requirements.txt":
                continue
            assert _PIN_RE.match(ln), (
                f"requirements-dev.txt: «{ln}» — не точный пин (==)")

    def test_key_packages_match_installed(self):
        """Пины не оторвались от реальности: основные пакеты ссылаются
        на установленные версии (то, на чём гоняются тесты)."""
        from importlib.metadata import version

        pins: dict[str, str] = {}
        for ln in _lines("requirements.txt"):
            name, _, ver = ln.partition("==")
            pins[name.split("[")[0].lower().replace("_", "-")] = ver
        for pkg in ("aiogram", "sqlalchemy", "aiosqlite", "asyncpg",
                    "httpx", "curl-cffi", "python-dotenv"):
            assert pkg in pins, f"{pkg} отсутствует в requirements.txt"
            assert pins[pkg] == version(pkg).lower(), (
                f"{pkg}: пин {pins[pkg]} != установленная "
                f"{version(pkg)} — тесты гоняются не на том, что в пине")
