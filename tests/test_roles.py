"""Тесты словаря ролей и матчинга кандидат ↔ вакансия."""
from app.roles import ROLES_BY_SLUG, match_candidate, tag_vacancy_roles


class TestTagging:
    def test_python_title(self):
        roles = tag_vacancy_roles("Senior Python Developer", ["python"], "нужен опыт")
        assert "python" in roles

    def test_account_manager_igaming(self):
        roles = tag_vacancy_roles(
            "Account Manager (iGaming)", [],
            "ведение партнёров, работа с аффилиатами")
        assert "account_manager" in roles

    def test_qa(self):
        roles = tag_vacancy_roles("QA Engineer", ["selenium"], "автотесты")
        assert "qa" in roles

    def test_media_buyer(self):
        roles = tag_vacancy_roles("Media Buyer", [], "арбитраж трафика, facebook")
        assert "affiliate" in roles

    def test_no_false_positive(self):
        # «продаж*» теперь находит словоформы, поэтому пример без «продаж»-стема
        roles = tag_vacancy_roles("Менеджер по закупкам", [],
                                  "работа с поставщиками и складом")
        assert roles == []


class TestMatching:
    def test_role_intersect(self):
        assert match_candidate(["python"], ["senior"], False, ["python"], "senior")

    def test_no_intersect(self):
        assert not match_candidate(["python"], ["senior"], False, ["qa"], "senior")

    def test_want_all(self):
        assert match_candidate([], [], True, ["qa"], "junior")

    def test_level_adjacent(self):
        # вакансия senior видна middle и lead — соседние уровни
        assert match_candidate(["python"], ["middle"], False, ["python"], "senior")
        assert match_candidate(["python"], ["lead"], False, ["python"], "senior")
        assert not match_candidate(["python"], ["junior"], False, ["python"], "senior")

    def test_unknown_grade_matches(self):
        assert match_candidate(["python"], ["junior"], False, ["python"], "")

    def test_c_level(self):
        assert match_candidate(["product"], ["c_level"], False, ["product"], "c_level")
        assert match_candidate(["product"], ["lead"], False, ["product"], "c_level")
        # senior — через два уровня от C-Level: не матчим (сознательно)
        assert not match_candidate(["product"], ["senior"], False, ["product"], "c_level")


class TestDictionary:
    def test_all_slugs_unique(self):
        slugs = [r.slug for r in ROLES_BY_SLUG.values()]
        assert len(slugs) == len(set(slugs))

    def test_roles_lookup(self):
        assert ROLES_BY_SLUG["python"].title == "Python Developer"
