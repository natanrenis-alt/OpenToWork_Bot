"""v1.8 T8: креды hirify не лежат в GitHub Variables.

Раньше register_hirify.py писал OTW_HIRIFY_COOKIE/EMAIL/PASSWORD в
Actions Variables — открытый текст, виден всем с доступом к репозиторию
и не маскируется в логах. Теперь: значения маскируются (::add-mask),
лежат только в GitHub Secrets и доставляются переменными сервиса воркера
на Railway (GraphQL variableUpsert, backboard.railway.com/graphql/v2);
старые Variables удаляются best-effort DELETE'ом; без Railway-секретов
скрипт завершается кодом 1.
"""
import importlib.util
import inspect
import json
import re
from pathlib import Path

import httpx
import pytest

TOOL = Path(__file__).resolve().parent.parent / "tools" / "register_hirify.py"


def load_tool():
    """Импорт скрипта по пути (tools/ — не пакет, Docker-образ не трогаем)."""
    spec = importlib.util.spec_from_file_location("register_hirify", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


RAILWAY_ENV = {
    "RAILWAY_API_TOKEN": "rail-token-x",
    "RAILWAY_PROJECT_ID": "prj-123",
    "RAILWAY_ENVIRONMENT_ID": "env-456",
    "RAILWAY_WORKER_SERVICE_ID": "srv-789",
}


@pytest.fixture
def tool():
    return load_tool()


class TestPushToRailway:
    async def test_graphql_request_with_bearer(self, tool, monkeypatch):
        """push_to_railway шлёт корректный GraphQL-запрос с Bearer-токеном
        и полным input (projectId/environmentId/serviceId/name/value)."""
        for k, v in RAILWAY_ENV.items():
            monkeypatch.setenv(k, v)
        captured: dict = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["auth"] = request.headers.get("Authorization")
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json={"data": {"variableUpsert": True}})

        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as client:
            body = await tool.push_to_railway(
                "HIRIFY_COOKIE", "session=abc", client=client)

        assert captured["url"] == "https://backboard.railway.com/graphql/v2"
        assert captured["auth"] == "Bearer rail-token-x"
        assert captured["body"]["query"] == (
            "mutation variableUpsert($input: VariableUpsertInput!) "
            "{ variableUpsert(input: $input) }")
        assert captured["body"]["variables"]["input"] == {
            "projectId": "prj-123",
            "environmentId": "env-456",
            "serviceId": "srv-789",
            "name": "HIRIFY_COOKIE",
            "value": "session=abc",
        }
        assert body == {"data": {"variableUpsert": True}}

    async def test_graphql_errors_raise(self, tool, monkeypatch):
        """Ошибки GraphQL (не 200 в errors) — исключение, не тихий успех."""
        for k, v in RAILWAY_ENV.items():
            monkeypatch.setenv(k, v)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "errors": [{"message": "bad token"}]})

        async with httpx.AsyncClient(
                transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(RuntimeError, match="bad token"):
                await tool.push_to_railway("HIRIFY_EMAIL", "x@y.z",
                                           client=client)


class TestNoVariablesWrites:
    def test_no_set_gh_variable_and_no_post_patch(self, tool):
        """Функция set_gh_variable удалена; к /actions/variables скрипт
        обращается только DELETE'ом (чистка старых значений)."""
        src = inspect.getsource(tool)
        assert "def set_gh_variable" not in src
        assert "OTW_HIRIFY_COOKIE" in src          # чистка старых значений
        # ищем обращения к actions/variables и проверяем метод запроса
        methods = re.findall(
            r'method="(\w+)"[^)]*?actions/variables|'
            r'actions/variables[^"]*"[^"]*method="(\w+)"', src)
        # во всех вхождениях единственный метод — DELETE
        occurrences = [
            m[0] or m[1] for m in methods if (m[0] or m[1])]
        assert occurrences, "обращения к actions/variables должны быть"
        assert set(occurrences) == {"DELETE"}

    def test_delete_gh_variable_ignores_missing_env(self, tool, capsys):
        """Без PAT_TOKEN/GITHUB_REPOSITORY чистка молча пропускается."""
        import os

        saved = {k: os.environ.pop(k, None)
                 for k in ("PAT_TOKEN", "GITHUB_REPOSITORY")}
        try:
            tool.delete_gh_variable("OTW_HIRIFY_COOKIE")   # не падает
        finally:
            for k, v in saved.items():
                if v is not None:
                    os.environ[k] = v
        assert "пропуск" in capsys.readouterr().out


class TestRailwayEnvRequired:
    def test_missing_env_returns_none(self, tool, monkeypatch):
        for k in RAILWAY_ENV:
            monkeypatch.delenv(k, raising=False)
        assert tool._railway_env() is None

    def test_partial_env_returns_none(self, tool, monkeypatch):
        for i, (k, v) in enumerate(RAILWAY_ENV.items()):
            monkeypatch.setenv(k, v)
            if i == 2:
                break                      # три из четырёх — мало
        monkeypatch.delenv("RAILWAY_WORKER_SERVICE_ID", raising=False)
        assert tool._railway_env() is None

    def test_full_env(self, tool, monkeypatch):
        for k, v in RAILWAY_ENV.items():
            monkeypatch.setenv(k, v)
        assert tool._railway_env() == ("rail-token-x", "prj-123",
                                       "env-456", "srv-789")

    async def test_main_without_railway_env_exits_one(self, tool, monkeypatch):
        """Без Railway-секретов main() завершается кодом 1 с сообщением;
        креды при этом успевают уйти в GitHub Secrets (больше никуда)."""
        import asyncio

        for k in RAILWAY_ENV:
            monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("PAT_TOKEN", "t")
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
        # сеть не дёргаем: чистка переменных и секреты — заглушки
        monkeypatch.setattr(tool, "delete_gh_variable", lambda name: None)
        secrets_written: list[str] = []
        monkeypatch.setattr(tool, "set_gh_secret",
                            lambda name, value: secrets_written.append(name))
        monkeypatch.setattr(tool, "_verify_cookie", _async_true)

        class FakeResponse:
            status_code = 200

            def json(self):
                return {}

            @property
            def text(self):
                return "{}"

        class FakeClient:
            def __init__(self, **kw):
                self.cookies = {"XSRF-TOKEN": "tok", "session": "sess"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, **kw):
                return FakeResponse()

            async def post(self, url, json=None, headers=None):
                if "register/start" in url:
                    return type("R", (), {
                        "status_code": 200,
                        "json": lambda self: {"registration_token": "rt"},
                        "text": "{}"})()
                if "register/verify" in url:
                    return type("R", (), {
                        "status_code": 200,
                        "json": lambda self: {"id": 7},
                        "text": "{}"})()
                return FakeResponse()

        class FakeMail:
            address = "hirify-x@y.z"

            async def ensure(self) -> None:
                return None

            async def wait_otp(self) -> str:
                return "123456"

            async def delete(self) -> None:
                return None

        monkeypatch.setattr(tool, "TempMail", lambda: FakeMail())
        monkeypatch.setattr(tool.httpx, "AsyncClient",
                            lambda **kw: FakeClient())
        code = await asyncio.wait_for(tool.main(), timeout=5)
        assert code == 1
        # креды ушли в Secrets (и больше никуда)
        assert secrets_written == ["HIRIFY_COOKIE", "HIRIFY_EMAIL",
                                   "HIRIFY_PASSWORD"]


async def _async_true(*args, **kwargs) -> bool:
    return True


class TestWorkflowPinned:
    def test_workflow_has_railway_secrets_and_permissions(self):
        """Воркфлоу передаёт 4 Railway-секрета и ограничивает права."""
        wf = (Path(__file__).resolve().parent.parent
              / ".github" / "workflows" / "hirify_auth.yml").read_text()
        for secret in ("RAILWAY_API_TOKEN", "RAILWAY_PROJECT_ID",
                       "RAILWAY_ENVIRONMENT_ID", "RAILWAY_WORKER_SERVICE_ID"):
            assert f"secrets.{secret}" in wf, secret
        assert "contents: read" in wf
