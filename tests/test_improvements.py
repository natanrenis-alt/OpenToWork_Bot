"""Тесты точечных исправлений (P0-1 …)."""
import logging

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import SendMessage

from app import repo, runner, tg_channels
from app.models import utcnow
from app.roles import match_candidate, tag_vacancy_roles
from app.runner import _detach_routers, build_admin_dispatcher, pump_once
from tests import tgmock
from tests.tgmock import msg, upd
from tests.test_repo import make_pv


class TestCurlCffiTransport:
    """P0-1: curl_cffi импортируется из curl_cffi.requests и реально поднимается."""

    def test_import_path_fixed(self):
        pytest.importorskip("curl_cffi")
        assert tg_channels.HAS_CURL_CFFI is True
        assert tg_channels.CurlAsyncSession is not None

    async def test_open_chooses_curl_transport(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        try:
            assert client._curl is not None
            assert client._httpx is None
        finally:
            await client.close()

    async def test_open_is_idempotent(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        first = client._curl
        await client.open()  # второй вызов не пересоздаёт транспорт
        try:
            assert client._curl is first
        finally:
            await client.close()

    async def test_close_resets_transport(self):
        pytest.importorskip("curl_cffi")
        client = tg_channels.ChannelClient(timeout=7.5)
        await client.open()
        await client.close()
        assert client._curl is None and client._httpx is None


# ------------------------------------------------------------------ P0-2

ADMIN = 8111750343


def raise_forbidden(bot, method):
    raise TelegramForbiddenError(method=method,
                                 message="Forbidden: bot was blocked by the user")


def raise_too_long(bot, method):
    raise TelegramBadRequest(method=method,
                             message="Bad Request: message is too long")


@pytest.fixture(autouse=True)
def _reset_runner_state():
    """Изолируем модульные счётчики насоса между тестами."""
    runner._PUMP_FAILS.clear()
    runner._ADMIN_DOWN_LAST_LOG = None
    yield
    runner._PUMP_FAILS.clear()
    runner._ADMIN_DOWN_LAST_LOG = None


async def seed_pending(env, external_id: str) -> int:
    async with env.sessions() as s:
        v = await repo.insert_parsed_vacancy(s, make_pv(external_id=external_id))
        await s.commit()
        return v.id


class TestPumpAdminUnavailable:
    """P0-2: недоступность админ-чата не «сжигает» вакансии."""

    async def test_pushed_at_committed_per_card(self, env, monkeypatch):
        """T7.2: pushed_at коммитится сразу после каждой карточки — во
        время паузы между карточками отдельная сессия уже видит отметку
        первой (падение посреди прохода больше не теряет её)."""
        vid1 = await seed_pending(env, "tg:imp/c1")
        vid2 = await seed_pending(env, "tg:imp/c2")
        seen = {"during_pause": None}

        async def _pause(sec):
            async with env.sessions() as s2:
                v1 = await repo.get_vacancy(s2, vid1)
                seen["during_pause"] = v1.pushed_at is not None
            return None

        monkeypatch.setattr(runner.asyncio, "sleep", _pause)
        await pump_once(env.ctx)
        assert seen["during_pause"] is True   # отметка была в БД ещё в паузе
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid2)).pushed_at is not None

    async def test_forbidden_never_burns_vacancies(self, env):
        vid = await seed_pending(env, "tg:imp/f1")
        env.ctx.admin_bot.session.results[SendMessage] = raise_forbidden
        for _ in range(10):
            await pump_once(env.ctx)
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "pending"
            assert v.pushed_at is None
        assert runner._PUMP_FAILS == {}

    async def test_admin_down_log_throttled(self, env, caplog):
        await seed_pending(env, "tg:imp/l1")
        env.ctx.admin_bot.session.results[SendMessage] = raise_forbidden
        with caplog.at_level(logging.ERROR, logger="otw.runner"):
            for _ in range(3):
                await pump_once(env.ctx)
        down = [r for r in caplog.records if "нажать /start" in r.getMessage()]
        assert len(down) == 1  # раз в 10 минут, а не на каждый проход

    async def test_mixed_pass_commits_sent_and_aborts(self, env):
        vid1 = await seed_pending(env, "tg:imp/m1")
        vid2 = await seed_pending(env, "tg:imp/m2")
        calls = {"n": 0}

        def _flaky(bot, method):
            calls["n"] += 1
            if calls["n"] > 1:
                raise TelegramForbiddenError(method=method, message="Forbidden")
            return bot.session._default(bot, method)

        env.ctx.admin_bot.session.results[SendMessage] = _flaky
        await pump_once(env.ctx)
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid1)).pushed_at is not None
            assert (await repo.get_vacancy(s, vid2)).pushed_at is None
        assert runner._PUMP_FAILS.get(vid2) is None

    async def test_chat_not_found_is_global_too(self, env):
        vid = await seed_pending(env, "tg:imp/c1")

        def _no_chat(bot, method):
            raise TelegramBadRequest(method=method,
                                     message="Bad Request: chat not found")

        env.ctx.admin_bot.session.results[SendMessage] = _no_chat
        for _ in range(6):
            await pump_once(env.ctx)
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid)).pushed_at is None

    async def test_card_error_burns_after_five(self, env):
        vid = await seed_pending(env, "tg:imp/t1")
        env.ctx.admin_bot.session.results[SendMessage] = raise_too_long
        for _ in range(4):
            await pump_once(env.ctx)
            async with env.sessions() as s:
                assert (await repo.get_vacancy(s, vid)).pushed_at is None
        await pump_once(env.ctx)  # пятая карточечная неудача подряд
        async with env.sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.pushed_at is not None
            assert v.status == "pending"
        assert runner._PUMP_FAILS == {}


class TestAdminbotRequeue:
    def _admin_dp(self, env):
        _detach_routers()
        return build_admin_dispatcher(env.ctx)

    async def test_start_shows_two_counters(self, env):
        approved = await seed_pending(env, "tg:imp/s1")
        await seed_pending(env, "tg:imp/s2")
        await seed_pending(env, "tg:imp/s3")
        pushed = await seed_pending(env, "tg:imp/s4")
        async with env.sessions() as s:
            await repo.decide_vacancy(s, approved, True, 1)
            (await repo.get_vacancy(s, pushed)).pushed_at = utcnow()
            await s.commit()
        await self._admin_dp(env).feed_update(
            env.admin_bot, upd(1, message=msg("/start", ADMIN)))
        text = tgmock.sent_texts(env.admin_bot)[-1]
        assert "В очереди на отправку: 2" in text
        assert "Всего в статусе pending: 3" in text

    async def test_requeue_returns_vacancies(self, env):
        vid = await seed_pending(env, "tg:imp/r1")
        async with env.sessions() as s:
            (await repo.get_vacancy(s, vid)).pushed_at = utcnow()
            await s.commit()
        runner._PUMP_FAILS[vid] = 3
        await self._admin_dp(env).feed_update(
            env.admin_bot, upd(1, message=msg("/requeue", ADMIN)))
        assert "Возвращено в очередь: 1" in tgmock.sent_texts(env.admin_bot)[-1]
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, vid)).pushed_at is None
        assert runner._PUMP_FAILS == {}

    async def test_requeue_admin_only(self, env):
        await self._admin_dp(env).feed_update(
            env.admin_bot, upd(1, message=msg("/requeue", 42)))
        assert "Только для администратора" in tgmock.sent_texts(env.admin_bot)[-1]

    async def test_requeue_counts_only_requeued(self, env):
        # одна уже в очереди (pushed_at=NULL), вторая «застряла»
        await seed_pending(env, "tg:imp/q1")
        stuck = await seed_pending(env, "tg:imp/q2")
        async with env.sessions() as s:
            (await repo.get_vacancy(s, stuck)).pushed_at = utcnow()
            await s.commit()
        await self._admin_dp(env).feed_update(
            env.admin_bot, upd(1, message=msg("/requeue", ADMIN)))
        assert "Возвращено в очередь: 1" in tgmock.sent_texts(env.admin_bot)[-1]


# ------------------------------------------------------------------ P0-3

class TestRoleTaggingV2:
    """P0-3: strong/weak ключи, словоформы, пороги и новые роли."""

    def test_wordforms_found(self):
        # раньше «мобильн», «продаж», «финанс», «юрист» искались целыми словами
        assert "mobile" in tag_vacancy_roles("Мобильный разработчик", [], "")
        assert "sales_manager" in tag_vacancy_roles(
            "Ищем менеджеров по продажам", [], "")
        assert "finance" in tag_vacancy_roles("Финансовый аналитик", [], "")
        assert "lawyer" in tag_vacancy_roles("Вакансия для юриста", [], "")
        # намеренное изменение поведения: «продажа» — словоформа «продаж*»
        assert "sales_manager" in tag_vacancy_roles(
            "Продавец цветов", [], "продажа букетов на рынке")

    def test_new_roles_in_title(self):
        cases = {
            "Senior Java Developer": "java",
            "Джава разработчик": "java",
            "PHP Developer": "php",
            "Go-разработчик": "golang",
            "Golang Backend Developer": "golang",
            "Разработчик на Go": "golang",
            ".NET / C# Developer": "dotnet",
            "ASP.NET Developer": "dotnet",
            "C++ Developer": "cpp",
            "Ruby on Rails Developer": "ruby",
            "Программист 1С": "onec",
        }
        for title, slug in cases.items():
            assert slug in tag_vacancy_roles(title, [], ""), title

    def test_java_vs_javascript_boundary(self):
        # граница слова: javascript не должен тегать java
        assert "java" not in tag_vacancy_roles("JavaScript Developer", [], "")

    def test_strong_skill_tags_alone(self):
        # strong в навыках +3 — уже порог
        assert "python" in tag_vacancy_roles("Разработчик", ["django"], "")
        assert "java" in tag_vacancy_roles(
            "Вакансия для Java Developer", ["spring"], "")

    def test_weak_needs_combo(self):
        # seo/smm теперь strong у маркетинга (покрытие SEO-вакансий);
        # слабый ключ в навыках сам тега не ставит — только с описанием.
        # v1.8 T4: kotlin переехал из weak mobile в weak backend — комбо
        # проверяем на swift (остался weak у mobile)
        assert "mobile" not in tag_vacancy_roles("Специалист", ["swift"], "")
        assert "mobile" in tag_vacancy_roles(
            "Специалист", ["swift"], "swift и android")
        assert "backend" in tag_vacancy_roles(
            "Специалист", ["kotlin"], "бэкенд на sql")

    def test_desc_window_600(self):
        # описание учитывается только в первых 600 символах и само тег не
        # ставит: доводит до порога лишь частичное совпадение в навыках
        # (v1.8 T4: swift вместо kotlin — kotlin больше не weak у mobile)
        inside = "android " + "x" * 580
        assert "mobile" in tag_vacancy_roles("Разработчик", ["swift"], inside)
        beyond = "x" * 600 + " android"
        assert "mobile" not in tag_vacancy_roles(
            "Разработчик", ["swift"], beyond)

    def test_strong_desc_capped_never_tags(self):
        # сильный ключ в описании больше не ставит тег (раньше давал ровно
        # порог — отсюда лишние роли из текста про compliance/java); тот же
        # ключ в навыках тег ставит
        assert tag_vacancy_roles("Вакансия", [], "django") == []
        assert tag_vacancy_roles("Вакансия", ["django"], "") == ["python"]

    def test_desc_capped_at_two(self):
        # описание даёт максимум 2 очка на роль, сколько бы ключей ни упомянуть:
        # пайл ключей в теле не вытесняет заголовок из топа
        roles = tag_vacancy_roles(
            "Frontend Developer", [],
            "react seo smm growth performance креативщик django")
        assert roles == ["frontend"]

    def test_sorted_by_score_desc(self):
        # v2.0 T3: «разработчик игр*» стал strong у gamedev — 6 сверху
        # слабых (игров* в заголовке 2 + unity в навыках 1 + casino game
        # в описании, кап 2): против python 6 — gamedev впереди, порядок
        # по убыванию баллов
        roles = tag_vacancy_roles(
            "Разработчик игровых автоматов (python)", ["unity"],
            "casino game студия")
        assert roles[0] == "gamedev"
        assert roles == ["gamedev", "python"]

    def test_max_four_roles_by_score(self):
        roles = tag_vacancy_roles("Python React Java PHP Go Developer", [], "")
        assert len(roles) == 4
        assert set(roles) == {"python", "frontend", "java", "php"}

    def test_matching_unchanged(self):
        assert match_candidate(["python"], ["senior"], False, ["python"], "middle")
        assert not match_candidate(["python"], ["senior"], False, ["qa"], "senior")
