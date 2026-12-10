"""v1.8 T4: пробелы словаря ролей и ложные срабатывания + /retag.

Новые роли: nodejs, rust, scala (блок технологий), product_analyst,
management, customer_success, video, producer, player_acquisition.
kotlin убран из weak мобильной роли (теперь weak у backend) —
«Senior Backend (Kotlin)» больше не даёт mobile.
/retag в предложке перетегирует pending/approved вакансии без ролей.
"""
import pytest

from app import repo
from app.roles import ROLES, ROLES_BY_SLUG, tag_vacancy_roles
from app.runner import _detach_routers, build_admin_dispatcher
from tests import tgmock
from tests.tgmock import msg, upd
from tests.test_repo import make_pv

ADMIN = 8111750343

NEW_ROLE_CASES = [
    ("Node.js Developer", "nodejs"),
    ("Rust Engineer", "rust"),
    ("Product Analyst", "product_analyst"),
    ("Scala Developer", "scala"),
    ("Chief Executive Officer", "management"),
    ("Customer Success Manager", "customer_success"),
    ("Video Editor", "video"),
    ("Продюсер", "producer"),
    ("Менеджер по привлечению игроков", "player_acquisition"),
]


class TestNewRoles:
    @pytest.mark.parametrize("title,slug", NEW_ROLE_CASES)
    def test_single_role(self, title, slug):
        assert tag_vacancy_roles(title, [], "") == [slug]

    def test_kotlin_backend_not_mobile(self):
        # kotlin — слабый ключ backend, не mobile
        assert tag_vacancy_roles("Senior Backend (Kotlin)", [], "") == ["backend"]

    def test_mobile_still_works(self):
        # мобильная роль живёт по android/ios/flutter/swift
        assert "mobile" in tag_vacancy_roles("Android Developer (Kotlin)", [], "")

    def test_roles_registered(self):
        for _, slug in NEW_ROLE_CASES:
            assert slug in ROLES_BY_SLUG

    def test_roles_kb_pages_cover_all(self):
        # v1.8 T4: пагинация выбора ролей справляется с >34 ролями
        from app.keyboards import ROLES_PER_PAGE, roles_kb

        assert len(ROLES) > 34
        total_pages = (len(ROLES) + ROLES_PER_PAGE - 1) // ROLES_PER_PAGE
        seen: set[str] = set()
        for page in range(total_pages):
            kb = roles_kb(page, set())
            datas = [b.callback_data for row in kb.inline_keyboard for b in row]
            for d in datas:
                if d.startswith("cr:"):
                    seen.add(d.split(":")[1])
                    assert len(d.encode()) <= 64
                # навигация не вылетает за пределы
                if d.startswith("crp:") and not d.endswith("noop"):
                    assert 0 <= int(d.split(":")[1]) < total_pages
        assert seen == set(ROLES_BY_SLUG)

    def test_management_weak_founder(self):
        roles = tag_vacancy_roles("Co-Founder ищет команду", [], "")
        assert "management" in roles

    def test_video_motion_designer(self):
        assert "video" in tag_vacancy_roles("Motion Designer", [], "")

    def test_player_acquisition_ua_manager(self):
        assert "player_acquisition" in tag_vacancy_roles("UA Manager", [], "")


class TestRetagEmptyRoles:
    async def test_retag_only_empty(self, env):
        # симулируем вакансии, вставленные старым словарём (роли пустые):
        # CEO (pending) и Rust (approved); python-вакансия с ролями — не трогаем
        async with env.sessions() as s:
            ceo = await repo.insert_parsed_vacancy(s, make_pv(
                title="Chief Executive Officer", external_id="tg:t4/ceo"))
            rust = await repo.insert_parsed_vacancy(s, make_pv(
                title="Rust Engineer", external_id="tg:t4/rust"))
            py = await repo.insert_parsed_vacancy(s, make_pv(
                external_id="tg:t4/py"))
            # старый словарь не знал этих ролей — обнуляем как при вставке до v1.8
            (await repo.get_vacancy(s, ceo.id)).roles = []
            (await repo.get_vacancy(s, rust.id)).roles = []
            await repo.decide_vacancy(s, rust.id, True, ADMIN)
            await repo.decide_vacancy(s, py.id, True, ADMIN)
            await s.commit()
            py_roles_before = (await repo.get_vacancy(s, py.id)).roles
            approved_at_before = (await repo.get_vacancy(s, rust.id)).approved_at

            n, total = await repo.retag_empty_roles(s)
            await s.commit()

        assert total == 2 and n == 2
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, ceo.id)).roles == ["management"]
            assert (await repo.get_vacancy(s, rust.id)).roles == ["rust"]
            # роли и approved_at непустых вакансий не тронуты
            assert (await repo.get_vacancy(s, py.id)).roles == py_roles_before
            assert (await repo.get_vacancy(s, rust.id)).approved_at == approved_at_before

    async def test_retag_skips_rejected(self, env):
        async with env.sessions() as s:
            v = await repo.insert_parsed_vacancy(s, make_pv(
                title="Video Editor", external_id="tg:t4/rej"))
            (await repo.get_vacancy(s, v.id)).roles = []  # старый словарь
            await repo.decide_vacancy(s, v.id, False, ADMIN)
            await s.commit()
            n, total = await repo.retag_empty_roles(s)
            await s.commit()
        assert total == 0 and n == 0
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, v.id)).roles == []

    async def test_retag_unrecognized_stays_empty(self, env):
        async with env.sessions() as s:
            v = await repo.insert_parsed_vacancy(s, make_pv(
                title="Уникальный специалист", external_id="tg:t4/unk"))
            (await repo.get_vacancy(s, v.id)).roles = []  # старый словарь
            await s.commit()
            n, total = await repo.retag_empty_roles(s)
            await s.commit()
        assert total == 1 and n == 0
        async with env.sessions() as s:
            assert (await repo.get_vacancy(s, v.id)).roles == []


class TestRetagCommand:
    async def test_retag_command(self, env):
        async with env.sessions() as s:
            v = await repo.insert_parsed_vacancy(s, make_pv(
                title="Продюсер проектов", external_id="tg:t4/cmd"))
            (await repo.get_vacancy(s, v.id)).roles = []  # старый словарь
            await s.commit()
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, message=msg("/retag", ADMIN)))
        assert "Перетегировано: 1 из 1 без ролей" in tgmock.sent_texts(
            env.admin_bot)[-1]

    async def test_retag_admin_only(self, env):
        _detach_routers()
        adp = build_admin_dispatcher(env.ctx)
        await adp.feed_update(env.admin_bot, upd(
            1, message=msg("/retag", 42)))
        assert "Только для администратора" in tgmock.sent_texts(env.admin_bot)[-1]
