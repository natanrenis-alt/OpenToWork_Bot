"""v2.4 T1: GET /health на порту PORT — общий модуль бота и воркера.

«Пульс» петли — time.monotonic() начала каждой итерации (в том числе,
когда процесс ждёт своей очереди: не-лидер бота ждёт polling-lock, воркер
спит между проходами — пульс пишется и там). /health отвечает, сколько
секунд прошло с последней итерации каждой петли; петля старше
LOOP_STALE_SEC (или ни разу не билась) — 503, процесс нездоров.

До v2.4 механика жила в app/runner.py и была доступна только боту;
воркер на Railway не мог проходить healthcheck. Теперь оба сервиса
поднимают сервер через этот модуль со СВОИМ списком петель
(бот: pump/tick/instant, воркер: pass).
"""
from __future__ import annotations

import logging
import os
import time

# петля старше LOOP_STALE_SEC — сервис считается нездоровым (503)
LOOP_STALE_SEC = 300

_LOOP_BEAT: dict[str, float] = {}

log = logging.getLogger("otw.health")


def beat(name: str) -> None:
    """Отметить начало итерации петли name."""
    _LOOP_BEAT[name] = time.monotonic()


def payload(loop_names: tuple[str, ...],
            now: float | None = None) -> tuple[int, dict]:
    """(HTTP-статус, JSON-тело): возраст каждой петли из loop_names, сек.

    Любая петля старше LOOP_STALE_SEC (или ни разу не билась) — 503 со
    статусом stale, иначе 200 со статусом ok.
    """
    now = time.monotonic() if now is None else now
    loops: dict[str, float | None] = {}
    for name in loop_names:
        b = _LOOP_BEAT.get(name)
        loops[name] = None if b is None else round(now - b, 1)
    stale = any(age is None or age > LOOP_STALE_SEC for age in loops.values())
    if stale:
        return 503, {"status": "stale", "loops": loops}
    return 200, {"status": "ok", "loops": loops}


def make_app(loop_names: tuple[str, ...]):
    """Мини-приложение aiohttp: единственный маршрут GET /health."""
    from aiohttp import web

    async def handler(request: "web.Request") -> "web.Response":  # noqa: ANN401
        status, body = payload(loop_names)
        return web.json_response(body, status=status)

    app = web.Application()
    app.router.add_get("/health", handler)
    return app


async def start_server(loop_names: tuple[str, ...]):
    """Поднять GET /health на порту из переменной PORT (задаёт Railway).

    PORT не задан (локальный запуск, тесты) — сервер не поднимаем,
    возвращаем None. PORT не число — предупреждение, тоже None.
    Возвращает web.AppRunner (для cleanup при остановке).
    """
    from aiohttp import web

    port_raw = (os.getenv("PORT") or "").strip()
    if not port_raw:
        return None
    try:
        port = int(port_raw)
    except ValueError:
        log.warning("PORT=%r не число — health-сервер не поднят", port_raw)
        return None
    web_runner = web.AppRunner(make_app(loop_names))
    await web_runner.setup()
    site = web.TCPSite(web_runner, "0.0.0.0", port)
    await site.start()
    log.info("Health-сервер: GET /health на порту %d (петли: %s)",
             port, "/".join(loop_names))
    return web_runner
