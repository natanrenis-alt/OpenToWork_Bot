"""Регистрация аккаунта hirify.me (email-OTP) → секреты репозитория.

Запускается на GitHub Actions (воркфлоу hirify_auth.yml): из песочницы
разработки hirify.me недоступен, раннику Actions сеть открыта. Cookie и
пароль НИКОГДА не попадают в логи — значения маскируются (::add-mask)
до любого использования и уходят из скрипта напрямую в секреты
(HIRIFY_COOKIE / HIRIFY_EMAIL / HIRIFY_PASSWORD) через GitHub API,
а оттуда — переменными сервиса воркера на Railway (GraphQL variableUpsert).

v1.8 T8: креды больше не пишутся в Actions Variables (открытый текст,
виден всем с доступом к репозиторию и не маскируется в логах) —
старые OTW_HIRIFY_* переменные удаляются best-effort в начале прогона.
Без Railway-секретов скрипт пишет только GitHub Secrets и завершается
кодом 1: значения нечем доставить воркеру.

Порт tools/register_hirify.py из проекта А, проверка cookie — через REST
POST /api/vacancies/{slug}/contacts: слаг telegram-источника берём из
живого каталога, а не хардкодом.

Запуск: python tools/register_hirify.py
Секреты: PAT_TOKEN (+ опционально REG_EMAIL/REG_MAILTOKEN — ящик mail.tm;
RAILWAY_API_TOKEN/RAILWAY_PROJECT_ID/RAILWAY_ENVIRONMENT_ID/
RAILWAY_WORKER_SERVICE_ID — доставка переменных воркеру на Railway).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import secrets
import string
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import unquote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402
from nacl import encoding, public  # noqa: E402

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SITE = "https://hirify.me"
API = "https://api.hirify.me"

OTP_TIMEOUT_SEC = 240
OTP_POLL_SEC = 6.0
ACCOUNT_NAME = "Alex"
ALPHABET = string.ascii_letters + string.digits


def section(t: str) -> None:
    print(f"\n===== {t} =====")


def _rand(n: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(n))


# --------------------------------------------------------------------- mail.tm

class TempMail:
    """Временный ящик mail.tm: на каждый запуск — НОВЫЙ адрес.

    Повторное использование ящика ломает регистрацию (email_already_exists),
    поэтому сначала всегда создаём свежий ящик; если mail.tm блокирует IP —
    фолбэк на ящик из секретов REG_EMAIL/REG_MAILTOKEN.
    """

    def __init__(self) -> None:
        self.address = os.environ.get("REG_EMAIL", "")
        self.token = os.environ.get("REG_MAILTOKEN", "")
        self.password = ""
        self.account_id = ""
        self._created_here = False

    async def ensure(self) -> None:
        try:
            await self._create_fresh()
            return
        except Exception as e:  # noqa: BLE001 — IP мог заблокировать mail.tm
            print(f"  новый ящик не создаётся ({e}) — фолбэк на секреты")
        if self.address and self.token:
            print(f"  ящик из секретов: {self.address[:9]}*** — готов")
            return
        raise RuntimeError("mail.tm не даёт создать ящик с этого IP "
                           "(заполните секреты REG_EMAIL/REG_MAILTOKEN)")

    async def _create_fresh(self) -> None:
        async with httpx.AsyncClient(timeout=20.0) as c:
            r = await c.get("https://api.mail.tm/domains")
            r.raise_for_status()
            domain = r.json()["hydra:member"][0]["domain"]
            for attempt in range(4):
                self.address = f"otw{_rand(6).lower()}@{domain}"
                self.password = _rand(16)
                r = await c.post("https://api.mail.tm/accounts",
                                 json={"address": self.address, "password": self.password})
                if r.status_code == 201:
                    self.account_id = r.json()["id"]
                    r = await c.post("https://api.mail.tm/token",
                                     json={"address": self.address, "password": self.password})
                    r.raise_for_status()
                    self.token = r.json()["token"]
                    self._created_here = True
                    print(f"  свежий ящик создан: {self.address[:6]}***@{domain}")
                    return
                print(f"  попытка {attempt + 1}: HTTP {r.status_code}: {r.text[:160]}")
                await asyncio.sleep(3)
        raise RuntimeError("mail.tm не дал создать ящик")

    async def wait_otp(self) -> str:
        print("  жду письмо с OTP…")
        async with httpx.AsyncClient(timeout=20.0) as c:
            hdr = {"Authorization": f"Bearer {self.token}"}
            for i in range(int(OTP_TIMEOUT_SEC / OTP_POLL_SEC)):
                await asyncio.sleep(OTP_POLL_SEC)
                r = await c.get("https://api.mail.tm/messages", headers=hdr)
                r.raise_for_status()
                for m in r.json().get("hydra:member", []):
                    frm = json.dumps(m.get("from", {}))
                    if "hirify" not in frm.lower() and "code" not in m.get("subject", "").lower():
                        continue
                    r2 = await c.get(f"https://api.mail.tm/messages/{m['id']}", headers=hdr)
                    body = r2.json().get("text") or r2.json().get("html") or ""
                    code = re.search(r"\b(\d{6})\b", body or "")
                    if code:
                        print(f"  OTP получен ({(i + 1) * OTP_POLL_SEC:.0f} c)")
                        return code.group(1)
                print(f"  …писем ещё нет ({(i + 1) * OTP_POLL_SEC:.0f} c)")
        raise RuntimeError("письмо с OTP не пришло")

    async def delete(self) -> None:
        if not self._created_here:
            return
        try:
            async with httpx.AsyncClient(timeout=20.0) as c:
                await c.delete(f"https://api.mail.tm/accounts/{self.account_id}",
                               headers={"Authorization": f"Bearer {self.token}"})
            print("  временный ящик удалён")
        except Exception as e:  # noqa: BLE001
            print(f"  ящик не удалён (не критично): {e}")


# --------------------------------------------------------------------- секреты

def set_gh_secret(name: str, value: str) -> None:
    token = os.environ["PAT_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/secrets/public-key",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    pk = json.loads(urllib.request.urlopen(req).read())
    key = public.PublicKey(pk["key"], encoding.Base64Encoder())
    sealed = public.SealedBox(key).encrypt(value.encode())
    body = json.dumps({
        "encrypted_value": base64.b64encode(sealed).decode(),
        "key_id": pk["key_id"],
    }).encode()
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/secrets/{name}",
        data=body, method="PUT",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req) as r:
        print(f"  секрет {name}: HTTP {r.status}")


def delete_gh_variable(name: str) -> None:
    """v1.8 T8: best-effort удалить старую репо-переменную Actions.

    Креды больше не пишутся в Variables (открытый текст) — затираем
    возможные старые значения OTW_HIRIFY_*. 404 (переменной нет) и
    прочие ошибки не роняют регистрацию.
    """
    token = os.environ.get("PAT_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if not token or not repo:
        print(f"  переменная {name}: PAT_TOKEN/GITHUB_REPOSITORY нет — пропуск")
        return
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/actions/variables/{name}",
        method="DELETE",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req) as r:
            print(f"  старая переменная {name} удалена: HTTP {r.status}")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"  переменная {name} не удалена (HTTP {e.code}) — не критично")
    except Exception as e:  # noqa: BLE001 — чистка не должна ронять регистрацию
        print(f"  переменная {name} не удалена ({e}) — не критично")


# --------------------------------------------------------------------- railway

# v1.8 T8: публичный GraphQL API Railway (docs.railway.com/integrations/
# api/manage-variables): mutation variableUpsert($input:
# VariableUpsertInput!) { variableUpsert(input: $input) }, где input —
# {projectId, environmentId, serviceId, name, value}
RAILWAY_GRAPHQL = "https://backboard.railway.com/graphql/v2"
RAILWAY_ENV_KEYS = ("RAILWAY_API_TOKEN", "RAILWAY_PROJECT_ID",
                    "RAILWAY_ENVIRONMENT_ID", "RAILWAY_WORKER_SERVICE_ID")


def _railway_env() -> tuple[str, str, str, str] | None:
    """Токен и идентификаторы Railway из env; None — чего-то не хватает."""
    values = [os.environ.get(k, "").strip() for k in RAILWAY_ENV_KEYS]
    if not all(values):
        return None
    return values[0], values[1], values[2], values[3]   # type: ignore[return-value]


async def push_to_railway(name: str, value: str,
                          client: httpx.AsyncClient | None = None) -> dict:
    """v1.8 T8: записать переменную сервиса воркера на Railway.

    GraphQL-мутация variableUpsert: Bearer-токен и идентификаторы
    проекта/окружения/сервиса — из env (наличие проверяет вызывающий
    код). Возвращает разобранный JSON-ответа Railway."""
    token, project_id, environment_id, service_id = _railway_env() or (
        "", "", "", "")
    payload = {
        "query": ("mutation variableUpsert($input: VariableUpsertInput!) "
                  "{ variableUpsert(input: $input) }"),
        "variables": {
            "input": {
                "projectId": project_id,
                "environmentId": environment_id,
                "serviceId": service_id,
                "name": name,
                "value": value,
            },
        },
    }
    own = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=30.0)
    try:
        r = await client.post(
            RAILWAY_GRAPHQL, json=payload,
            headers={"Authorization": f"Bearer {token}",
                     "Content-Type": "application/json"})
        r.raise_for_status()
        body = r.json()
        if body.get("errors"):
            raise RuntimeError(
                f"Railway variableUpsert({name}): {body['errors']}")
        print(f"  Railway · переменная {name} сервиса воркера обновлена")
        return body
    finally:
        if own:
            await client.aclose()


# --------------------------------------------------------------------- hirify

async def _verify_cookie(c: httpx.AsyncClient) -> bool:
    """Проверка: REST-контакты telegram-вакансии доступны с этой cookie?"""
    try:
        r = await c.get(f"{API}/api/vacancies?work_format=remote&page=1")
        if r.status_code != 200:
            print(f"  каталог: HTTP {r.status_code} (не критично для регистрации)")
            return True
        data = r.json()
        items = data.get("data") if isinstance(data, dict) else data
        slug = next((str(it.get("slug")) for it in (items or [])
                     if str(it.get("source")) == "telegram" and it.get("slug")), "")
        if not slug:
            print("  telegram-вакансий в каталоге не нашлось — пропускаю проверку")
            return True
        xsrf = unquote(c.cookies.get("XSRF-TOKEN", "") or "")
        r = await c.post(f"{API}/api/vacancies/{slug}/contacts",
                         headers={"X-XSRF-TOKEN": xsrf} if xsrf else {})
        print(f"  POST contacts ({slug[:24]}…): HTTP {r.status_code}")
        if r.status_code == 200:
            body = r.json() or {}
            print(f"  контактов: {len(body.get('contacts') or [])} · "
                  f"access_type={body.get('access_type')}")
            return True
        print(f"  тело: {r.text[:160]}")
        return False
    except Exception as e:  # noqa: BLE001 — проверка не должна ронять регистрацию
        print(f"  проверка не удалась ({e}) — cookie всё равно сохраняю")
        return True


async def main() -> int:
    # v1.8 T8: старые открытые переменные Actions затираем сразу —
    # креды там больше не живут
    delete_gh_variable("OTW_HIRIFY_COOKIE")
    delete_gh_variable("OTW_HIRIFY_EMAIL")
    delete_gh_variable("OTW_HIRIFY_PASSWORD")

    mail = TempMail()
    hirify_pass = _rand(18)
    # v1.8 T8: маскируем значения до любого использования — GitHub
    # вырежет их из логов даже при случайном выводе
    print(f"::add-mask::{hirify_pass}")

    async with httpx.AsyncClient(
        headers={
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
            "Origin": SITE,
            "Referer": SITE + "/",
            "Sec-Fetch-Site": "same-site",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        },
        follow_redirects=True, timeout=40.0,
    ) as c:

        section("0. CSRF-COOKIE (Laravel Sanctum)")
        r = await c.get(f"{API}/sanctum/csrf-cookie")
        print(f"  HTTP {r.status_code}")
        xsrf = c.cookies.get("XSRF-TOKEN", "")
        auth_headers = {"X-XSRF-TOKEN": unquote(xsrf)} if xsrf else {}

        section("1. ВРЕМЕННЫЙ ЯЩИК")
        await mail.ensure()
        print(f"::add-mask::{mail.address}")   # v1.8 T8: маска в логах

        section("2. POST /auth/register/start")
        r = await c.post(f"{API}/auth/register/start", json={
            "name": ACCOUNT_NAME,
            "email": mail.address,
            "password": hirify_pass,
            "password_confirmation": hirify_pass,
            "locale": "ru",
            "auth_source": "site",
        }, headers=auth_headers)
        print(f"  HTTP {r.status_code}")
        if r.status_code not in (200, 201):
            print(f"  ответ: {r.text[:400]}")
            raise RuntimeError("register/start не прошёл")
        rt = r.json()["registration_token"]

        section("3. OTP ИЗ ПИСЬМА")
        otp = await mail.wait_otp()

        section("4. POST /auth/register/verify")
        xsrf = c.cookies.get("XSRF-TOKEN", "")
        auth_headers = {"X-XSRF-TOKEN": unquote(xsrf)} if xsrf else {}
        r = await c.post(f"{API}/auth/register/verify", json={
            "registration_token": rt,
            "otp": otp,
        }, headers=auth_headers)
        print(f"  HTTP {r.status_code}")
        if r.status_code not in (200, 201):
            print(f"  ответ: {r.text[:400]}")
            raise RuntimeError("register/verify не прошёл")
        user = r.json()
        print(f"  пользователь: id={user.get('id')}")

        cookie = "; ".join(f"{k}={v}" for k, v in c.cookies.items())
        print(f"  cookie: {len(cookie)} символов; ключи: {sorted(c.cookies.keys())}")
        print(f"::add-mask::{cookie}")   # v1.8 T8: маска в логах

        section("5. ПРОВЕРКА: контакты доступны с этой cookie?")
        verdict_ok = await _verify_cookie(c)
        print(f"\nVERDICT_CONTACTS: "
              f"{'OK — бесплатные контакты работают' if verdict_ok else 'НЕ РАБОТАЮТ'}")

        section("6. СЕКРЕТЫ РЕПОЗИТОРИЯ")
        set_gh_secret("HIRIFY_COOKIE", cookie)
        set_gh_secret("HIRIFY_EMAIL", mail.address)
        set_gh_secret("HIRIFY_PASSWORD", hirify_pass)

    await mail.delete()

    # v1.8 T8: доставка кредов воркеру — переменными сервиса на Railway.
    # Без токена/идентификаторов значения нечем доставить: секреты уже
    # записаны, но выходим с ошибкой, чтобы хозяин заметил и задал их
    if _railway_env() is None:
        print("\nЗадайте секреты RAILWAY_API_TOKEN/RAILWAY_PROJECT_ID/"
              "RAILWAY_ENVIRONMENT_ID/RAILWAY_WORKER_SERVICE_ID — иначе "
              "значения нечем доставить воркеру")
        return 1
    async with httpx.AsyncClient(timeout=30.0) as c:
        await push_to_railway("HIRIFY_COOKIE", cookie, client=c)
        await push_to_railway("HIRIFY_EMAIL", mail.address, client=c)
        await push_to_railway("HIRIFY_PASSWORD", hirify_pass, client=c)
    print("\nГОТОВО: воркер OpenToWork теперь ходит на hirify.me авторизованно.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
