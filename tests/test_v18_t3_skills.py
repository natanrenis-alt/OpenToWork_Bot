"""v1.8 T3: ложные навыки — «go» из «we go beyond» не навык.

Неоднозначные короткие слова (go/express/bi/ml/ton/dao/dex/cex/tron/
polygon) засчитываются навыками только из заголовка, строки-списка
стека («Стек: …») или хэштега. Стоп-лист хэштегов — общий _GENERIC_TAGS
из parsing.py (добавлены vacancy/вакансии/it/hr/jobsearch…), служебные
теги больше не становятся навыками и не тянут роли.
"""
from app.textparse import parse_vacancy_text

PROBLEM_TEXT = (
    "Sales Manager (iGaming)\n"
    "We go beyond. Express your interest, BI team. 5000$\n"
    "#vacancy #job #remote #cpa #igaming\n"
    "@sales_hr_x")


class TestAmbiguousSkills:
    def test_problem_text_no_garbage(self):
        v = parse_vacancy_text(PROBLEM_TEXT)
        for garbage in ("go", "express", "bi", "vacancy", "remote"):
            assert garbage not in v.skills, garbage
        assert "cpa" in v.skills
        assert "igaming" in v.skills

    def test_stack_line_gives_go(self):
        v = parse_vacancy_text(
            "Backend разработчик\nСтек: Go, PostgreSQL\n@be_hr")
        assert "go" in v.skills
        assert "postgresql" in v.skills

    def test_stack_line_with_emoji_prefix(self):
        # _LABEL_LEAD из T2 допускает эмодзи/маркер перед «Стек:»
        v = parse_vacancy_text(
            "Backend разработчик\n▪️ Стек: Go, Docker\n@be_hr2")
        assert "go" in v.skills

    def test_latin_stack_line(self):
        v = parse_vacancy_text(
            "Data Engineer\nStack: Go, Kafka\n@de_hr_x")
        assert "go" in v.skills
        assert "kafka" in v.skills

    def test_requirements_line_gives_ml(self):
        v = parse_vacancy_text(
            "Product Manager\nТребования: ML basics, SQL\n@pm_hr_x")
        assert "ml" in v.skills

    def test_title_gives_go(self):
        v = parse_vacancy_text("Go Developer\n@go_hr_x")
        assert "go" in v.skills

    def test_body_phrase_not_go(self):
        v = parse_vacancy_text(
            "Sales Manager\nWe go beyond. 5000$\n@sm_hr_x")
        assert "go" not in v.skills

    def test_body_phrase_not_express_bi(self):
        v = parse_vacancy_text(
            "Sales Manager\nExpress your interest, BI team. 5000$\n@sm_hr")
        assert "express" not in v.skills
        assert "bi" not in v.skills

    def test_title_bi_counts(self):
        v = parse_vacancy_text("BI Analyst\n@bi_hr_x")
        assert "bi" in v.skills

    def test_hashtag_ton_counts(self):
        # неоднозначный навык хэштегом — засчитывается
        v = parse_vacancy_text("Marketing Manager\n#ton #marketing\n@mm_hr")
        assert "ton" in v.skills


class TestGenericHashtags:
    def test_generic_tags_not_skills(self):
        v = parse_vacancy_text(
            "Sales Manager\n#vacancy #vacancies #вакансии #it #itjobs #hr "
            "#jobsearch #работа_удаленно #ищуработу #нужнысотрудники\n@mm_hr")
        assert v.skills == []

    def test_old_stoplist_still_works(self):
        v = parse_vacancy_text("Sales Manager\n#вакансия #работа #job "
                               "#hiring #remote\n@mm_hr2")
        assert v.skills == []

    def test_specific_hashtag_still_counts(self):
        v = parse_vacancy_text("Manager\n#cpa #gambling\n@mgr_hr")
        assert "cpa" in v.skills
        assert "gambling" in v.skills
