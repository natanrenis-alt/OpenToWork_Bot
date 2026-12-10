"""v2.0 T3: словарь ролей — новые ключи, роль live_casino, дедуп тегов.

Позитивные примеры: каждое добавленное семейство ключей ставит ровно
ожидаемый тег. Негативные: чистые заголовки и «Head of Retention» не
обрастают новыми тегами. Дедуп: «support» рядом с «customer_support»
снимается без ИТ-ключей техподдержки и остаётся с ними.
"""
from __future__ import annotations

import pytest

from app.roles import ROLES, ROLES_BY_SLUG, tag_vacancy_roles


def tags(title: str, desc: str = "") -> list[str]:
    """v2.0 T3: теги по одному заголовку (и опционально описанию)."""
    return tag_vacancy_roles(title, [], desc)


@pytest.mark.parametrize("title,expected", [
    ("Risk Analyst", ["fraud"]),                       # risk analyst
    ("Support Agent", ["customer_support"]),           # support agent + дедуп
    ("Live Chat Operator", ["customer_support"]),      # live chat: weak→strong
    ("Slot Developer", ["gamedev"]),                  # slot developer
    ("Unity Developer", ["gamedev"]),                 # unity developer
    ("Bizdev Manager", ["sales_manager"]),             # bizdev
    ("Partner Manager", ["affiliate"]),                # partner manager
    ("Крупье", ["live_casino"]),                       # новая роль
])
def test_v20_t3_new_keys(title, expected):
    """v2.0 T3: добавленные ключи ставят ожидаемые теги."""
    assert tags(title) == expected


@pytest.mark.parametrize("title,expected", [
    ("Python Developer", ["python"]),
    ("Frontend Developer React", ["frontend"]),
    # v1.6: weak-заголовок стоит 3 — тег ставится и без strong; теги эти
    # были и ДО T3 — поведение не изменилось, новых тегов T3 не добавил
    ("Head of Retention", ["management", "crm"]),
])
def test_v20_t3_unchanged(title, expected):
    """v2.0 T3: поведение на старых заголовках не изменилось."""
    assert tags(title) == expected


class TestDedup:
    def test_v20_t3_support_dropped_without_it_keys(self):
        """v2.0 T3: «support» + «customer_support» без ИТ-ключей —
        остаётся только customer_support."""
        assert tags("Customer Support Specialist") == ["customer_support"]

    def test_v20_t3_support_kept_with_it_keys(self):
        """v2.0 T3: в тексте есть it support/helpdesk — техподдержка
        отличается от саппорта клиентов, оба тега остаются."""
        roles = tags("Customer Support Specialist",
                     "раньше сидел в it support и helpdesk")
        assert set(roles) == {"support", "customer_support"}


class TestAuditor:
    def test_v20_t3_internal_auditor_is_finance(self):
        """v2.0 T3: «внутренний аудитор» — финансы."""
        assert tags("Внутренний аудитор") == ["finance"]

    def test_v20_t3_bare_auditor_not_tagged(self):
        """v2.0 T3: одиночный «аудитор» больше не тегает финансы."""
        assert tags("Аудитор") == []

    def test_v20_t3_en_auditor_weak_only(self):
        """v2.0 T3: английский «Internal Auditor» — только weak-ключ
        «auditor»: при v1.6 (weak-заголовок = 3) тег finance ставится без
        strong — как задумано понижением до weak."""
        assert tags("Internal Auditor") == ["finance"]

    def test_v20_t3_smart_auditor_is_security(self):
        """v2.0 T3: аудит смарт-контрактов — ИБ, не финансы."""
        assert tags("Аудитор смарт контрактов") == ["security"]


class TestLiveCasino:
    def test_v20_t3_role_registered(self):
        """v2.0 T3: live_casino есть в словаре, в конце блока iGaming —
        сразу после gamedev, перед blockchain."""
        assert "live_casino" in ROLES_BY_SLUG
        slugs = [r.slug for r in ROLES]
        assert slugs.index("gamedev") < slugs.index("live_casino") \
            < slugs.index("blockchain")

    def test_v20_t3_in_keyboards(self):
        """v2.0 T3: клавиатуры ролей подхватывают новую роль (страница
        выбирается динамически — с 53 ролями это 5 страниц)."""
        from app.keyboards import ROLES_PER_PAGE, moderation_roles_kb, roles_kb
        from app.roles import ROLES

        slugs = [r.slug for r in ROLES]
        page = slugs.index("live_casino") // ROLES_PER_PAGE
        for kb in (roles_kb(page, set()),
                   moderation_roles_kb(1, page, set())):
            texts = [b.text for row in kb.inline_keyboard for b in row]
            assert any("Live Casino" in t for t in texts), texts[:8]
