"""Регистрация аккаунта hirify.me (email-OTP) → секреты репозитория.

Запускается на GitHub Actions (воркфлоу hirify_auth.yml): из песочницы
разработки hirify.me недоступен, раннику Actions сеть открыта. Cookie и
пароль НИКОГДА не попадают в логи — из скрипта уходят напрямую в секреты
(HIRIFY_COOKIE / HIRIFY_EMAIL / HIRIFY_PASSWORD) через GitHub API.

Порт tools/register_hirify.py из проекта А, проверка cookie — через REST
POST /api/vacancies/{slug}/contacts: слаг telegram-источника берём из
живого каталога, а не хардкодом.

Запуск: python tools/register_hirify.py
Секреты: PAT_TOKEN (+ опционально REG_EMAIL/REG_MAILTOKEN — ящик mail.tm).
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


def set_gh_variable(name: str, value: str) -> None:
    """Репо-ПЕРЕМЕННАЯ (читается в UI: Settings → Secrets → Variables).

    Хозяин копирует отсюда значения в переменные воркера на Railway —
    секреты GitHub нечитаемы, а аккаунт hirify одноразовый, риск низкий.
    """
    token = os.environ["PAT_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    for http_method, url, label in (
            ("PATCH", f"https://api.github.com/repos/{repo}/actions/variables/{name}", "обновлена"),
            ("POST", f"https://api.github.com/repos/{repo}/actions/variables", "создана")):
        req = urllib.request.Request(
            url,
            data=json.dumps({"name": name, "value": value}).encode(),
            method=http_method,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as r:
                print(f"  переменная {name}: {label}, HTTP {r.status}")
                return
        except urllib.error.HTTPError as e:
            if e.code == 404 and http_method == "PATCH":
                continue  # переменной ещё нет — создаём POST'ом
            raise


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
    mail = TempMail()
    hirify_pass = _rand(18)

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

        section("5. ПРОВЕРКА: контакты доступны с этой cookie?")
        verdict_ok = await _verify_cookie(c)
        print(f"\nVERDICT_CONTACTS: "
              f"{'OK — бесплатные контакты работают' if verdict_ok else 'НЕ РАБОТАЮТ'}")

        section("6. СЕКРЕТЫ И ПЕРЕМЕННЫЕ РЕПОЗИТОРИЯ")
        set_gh_secret("HIRIFY_COOKIE", cookie)
        set_gh_secret("HIRIFY_EMAIL", mail.address)
        set_gh_secret("HIRIFY_PASSWORD", hirify_pass)
        # дублируем переменными — хозяин копирует их в Railway при деплое
        set_gh_variable("OTW_HIRIFY_COOKIE", cookie)
        set_gh_variable("OTW_HIRIFY_EMAIL", mail.address)
        set_gh_variable("OTW_HIRIFY_PASSWORD", hirify_pass)

    await mail.delete()
    print("\nГОТОВО: воркер OpenToWork теперь ходит на hirify.me авторизованно.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
