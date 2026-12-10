"""v1.2 (блок I): теггинг ролей — точность и покрытие.

Раньше одна строчка про compliance/HR в теле Python-вакансии ставила
роли lawyer/hr, упоминание java/php — роли java/php: сильный ключ в
описании давал ровно пороговые 3 балла. Теперь описание — только
контекст (суммарно не больше +2), решают заголовок и навыки. Плюс
закрыты пустые категории: Team Lead, Community Manager, VIP Manager,
Data Engineer, Trader, SEO — раньше теггинг возвращал [].
"""
from app.roles import ROLES_BY_SLUG, match_candidate, tag_vacancy_roles


class TestNoFalsePositives:
    def test_frontend_with_compliance_and_hr_text(self):
        """Frontend Developer с обычным текстом про compliance и HR —
        только frontend, без lawyer/hr/marketing."""
        roles = tag_vacancy_roles(
            "Frontend Developer", [],
            "Мы делаем платформу для compliance-отрасли. В команде есть "
            "HR-отдел, культура роста, маркетинг поддерживает продукт.")
        assert roles == ["frontend"]

    def test_python_with_java_php_mentions(self):
        """Python-вакансия, в тексте упоминаются java и php, — только python."""
        roles = tag_vacancy_roles(
            "Python разработчик", [],
            "Стек: python, django. Будет плюсом опыт с java или php, "
            "java у нас не используется.")
        assert roles == ["python"]

    def test_desc_only_never_tags(self):
        """Перечисление специальностей в теле без должности в заголовке —
        тегов нет: описание само роль не ставит."""
        roles = tag_vacancy_roles(
            "Ищем специалиста в команду", [],
            "compliance, hr, маркетинг, продажи, юрист, бухгалтер")
        assert roles == []

    def test_javascript_not_java(self):
        """javascript не матчится как java (граница слова)."""
        roles = tag_vacancy_roles("Frontend Developer", ["javascript"], "")
        assert "java" not in roles

    def test_marketing_weak_not_from_desc(self):
        """«performance» в описании фронтенд-вакансии — не маркетинг."""
        roles = tag_vacancy_roles(
            "Frontend Developer", [],
            "оптимизация performance, рост метрик")
        assert roles == ["frontend"]


class TestCoverage:
    def test_team_lead(self):
        assert "teamlead" in tag_vacancy_roles(
            "Team Lead (Python)", [], "управление командой разработки")

    def test_team_lead_ru(self):
        assert "teamlead" in tag_vacancy_roles("Тимлид разработки", [], "")

    def test_community_manager(self):
        assert "community" in tag_vacancy_roles(
            "Community Manager (iGaming)", [], "ведение сообщества игроков")

    def test_vip_manager(self):
        assert "vip" in tag_vacancy_roles(
            "VIP Manager", [], "работа с VIP-игроками казино")

    def test_data_engineer(self):
        assert "data_engineer" in tag_vacancy_roles(
            "Data Engineer", ["airflow"], "ETL-пайплайны на airflow")

    def test_trader(self):
        assert "trader" in tag_vacancy_roles(
            "Trader (crypto)", [], "торговля на бирже")

    def test_seo_specialist(self):
        assert "marketing" in tag_vacancy_roles(
            "SEO-специалист", [], "поисковое продвижение сайтов")

    def test_smm_manager(self):
        assert "marketing" in tag_vacancy_roles("SMM-менеджер", [], "")

    def test_swift_title_is_mobile(self):
        """Weak-ключ в заголовке сам ставит тег: Swift-разработчик — mobile."""
        assert "mobile" in tag_vacancy_roles("Swift разработчик", [], "")

    def test_generic_title_skills_decide(self):
        """Безымянный заголовок: роль ставит раздел навыков."""
        assert "python" in tag_vacancy_roles(
            "Ищем разработчика", ["Python", "Django"], "")

    def test_desc_helps_partial_evidence(self):
        """Описание доводит до порога при частичном совпадении в навыках:
        swift в навыках (+1) + android в описании (+2, кап) = порог.
        (v1.8 T4: swift вместо kotlin — kotlin переехал в weak backend)"""
        assert "mobile" in tag_vacancy_roles(
            "Разработчик", ["swift"], "проект на android")


class TestRegression:
    def test_python_title(self):
        assert tag_vacancy_roles(
            "Senior Python Developer", ["python"], "нужен опыт") == ["python"]

    def test_account_manager_igaming(self):
        assert "account_manager" in tag_vacancy_roles(
            "Account Manager (iGaming)", [],
            "ведение партнёров, работа с аффилиатами")

    def test_qa(self):
        assert "qa" in tag_vacancy_roles("QA Engineer", ["selenium"], "автотесты")

    def test_media_buyer(self):
        assert "affiliate" in tag_vacancy_roles(
            "Media Buyer", [], "арбитраж трафика, facebook")

    def test_no_false_positive(self):
        assert tag_vacancy_roles(
            "Менеджер по закупкам", [],
            "работа с поставщиками и складом") == []

    def test_new_slugs_unique_and_titled(self):
        for slug in ("teamlead", "community", "vip", "data_engineer", "trader"):
            assert slug in ROLES_BY_SLUG
            assert ROLES_BY_SLUG[slug].title


class TestMatching:
    def test_role_intersect(self):
        assert match_candidate(["python"], ["senior"], False, ["python"], "senior")

    def test_no_intersect(self):
        assert not match_candidate(["python"], ["senior"], False, ["qa"], "senior")

    def test_want_all(self):
        assert match_candidate([], [], True, ["qa"], "junior")

    def test_new_roles_matchable(self):
        assert match_candidate(["teamlead"], ["lead"], False, ["teamlead"], "lead")
        assert match_candidate(["vip"], ["senior"], False, ["vip"], "senior")
