"""Блок B (v1.4): антискам-фильтр для постов каналов и вакансий рекрутеров.

Эвристика app/scam.py: правила со штрафными баллами, SCAM_BLOCK_SCORE (4)
— вакансия не принимается вовсе, SCAM_FLAG_SCORE (2) — предупреждение
«Возможный скам» в карточке модерации. hirify проверяет себя сам
(card.is_scam), поэтому фильтр стоит на путях каналов и рекрутеров.
"""
from dataclasses import replace

from sqlalchemy import func, select

from app import repo, texts
from app.adminbot import render_moderation_card
from app.models import Vacancy, utcnow
from app.scam import SCAM_BLOCK_SCORE, SCAM_FLAG_SCORE, scam_check
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_spec_c import _mk_recruiter

# ---------------------------------------------------------------- эвристика: положительные

# (текст, ожидаемые баллы) — каждое правило считается один раз, поэтому
# «платное обучение» и «предоплата» вместе дают один штраф (4+2=6)
SCAM_POSITIVE = [
    ("Нужны дропперы, обнал, оплата сразу", 4),
    ("Вакансия: курьер. Необходимо внести депозит 3000 руб. "
     "Гарантированный доход", 7),
    ("Easy money! Guaranteed income, pay a registration fee", 10),
    ("Платное обучение, предоплата, пассивный доход", 6),
    ("Работа на дому без вложений! Доход от 5000 в день. Пиши + в лс", 7),
]

SCAM_NEGATIVE = [
    "Affiliate Manager в iGaming. Оплата по KPI, ЗП $3000-5000. "
    "Обучение за счёт компании. Контакт @hr_anna",
    "Арбитражник в команду. Заливаем на FB, бюджет $200 в день, фикс + %. "
    "Пишите @recruiter_bob",
    "Retention Manager, FTD, депозиты, CRM. Оплачиваем обучение и английский. "
    "Удалённо",
    "Senior Python Developer, $5000 в месяц, Remote. "
    "Оплата обучения и конференций. @tl_dev",
]


class TestScamHeuristics:
    def test_block_threshold_is_four(self):
        assert SCAM_BLOCK_SCORE == 4
        assert SCAM_FLAG_SCORE == 2

    def test_positive_texts_blocked(self):
        for text, expected in SCAM_POSITIVE:
            verdict = scam_check(text)
            assert verdict.score >= SCAM_BLOCK_SCORE, (text, verdict)
            assert verdict.score == expected, (text, verdict)
            assert verdict.reasons, text

    def test_negative_texts_clean(self):
        for text in SCAM_NEGATIVE:
            verdict = scam_check(text)
            assert verdict.score == 0, (text, verdict)
            assert verdict.reasons == ()

    def test_each_rule_counted_once(self):
        verdict = scam_check("обнал обнал обнал кардинг")
        assert verdict.score == 4  # правило одно, сколько бы ни встречалось

    def test_long_text_truncated_to_6000(self):
        # скам-хвост за пределами первых 6000 символов не считается
        verdict = scam_check("честный текст " * 500 + " обнал")
        assert verdict.score == 0
        verdict2 = scam_check("обнал " + "честный текст " * 500)
        assert verdict2.score == 4

    def test_empty_text(self):
        assert scam_check("").score == 0
        assert scam_check(None).score == 0


# ---------------------------------------------------------------- интеграция: каналы

SCAM_CHANNEL_POST = (
    "Вакансия: менеджер по продажам.\n"
    "Необходимо внести депозит 3000 руб, гарантированный доход.\n"
    "Пишите @hr_scam"
)

CLEAN_CHANNEL_POST = (
    "Senior Python Developer\nУдалённо, 3000-5000$\nОпыт от 3 лет, "
    "Django, PostgreSQL. Обязанности: разработка сервиса. Отклик: @hr_ok"
)


class TestChannelScamFilter:
    async def test_scam_post_skipped_not_inserted(self, cfg, sessions):
        """Скам-пост канала не создаёт вакансию, skipped растёт, курсор
        всё равно двигается (следующий проход не вернётся к нему)."""
        from worker.main import Worker

        fresh = utcnow().isoformat()[:19]
        posts = [{"id": 3, "created_at": fresh, "text": CLEAN_CHANNEL_POST}]
        cfg = replace(cfg, hirify_enabled=False, worker_interval_min=1)

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                return posts if name == "test_jobs" else []

        async with sessions() as s:
            await repo.add_channel(s, "test_jobs")
            await s.commit()

        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)   # первое чтение — только курсор
            await s.commit()
        # новый скам-пост + обычный пост
        posts.append({"id": 5, "created_at": fresh, "text": SCAM_CHANNEL_POST})
        posts.append({"id": 6, "created_at": fresh, "text": CLEAN_CHANNEL_POST
                      + " (вторая команда)"})
        async with sessions() as s:
            inserted, skipped = await w.channels_pass(s)
            await s.commit()
        assert inserted == 1          # обычный пост прошёл
        assert skipped == 1           # скам — нет
        async with sessions() as s:
            exts = set(await s.scalars(select(Vacancy.external_id)))
            assert "tg:test_jobs/5" not in exts     # скам не вставлен
            assert "tg:test_jobs/6" in exts
            ch = [c for c in await repo.list_channels(s)
                  if c.name == "test_jobs"][0]
            assert ch.last_post_id == 6             # курсор прошёл мимо скама

    async def test_filter_disabled_lets_scam_through(self, cfg, sessions):
        from worker.main import Worker

        cfg = replace(cfg, hirify_enabled=False, scam_filter_enabled=False)
        fresh = utcnow().isoformat()[:19]
        posts = [{"id": 3, "created_at": fresh, "text": CLEAN_CHANNEL_POST}]

        class FakeClient:
            async def fetch_posts(self, name, **kwargs):
                return posts if name == "test_jobs" else []

        async with sessions() as s:
            await repo.add_channel(s, "test_jobs")
            await s.commit()
        w = Worker(cfg, channel_pause=0)
        w.channels = FakeClient()
        async with sessions() as s:
            await w.channels_pass(s)
            await s.commit()
        posts.append({"id": 4, "created_at": fresh, "text": SCAM_CHANNEL_POST})
        async with sessions() as s:
            inserted, _ = await w.channels_pass(s)
            await s.commit()
        assert inserted == 1  # выключенный фильтр пропускает (решение админа)


# ---------------------------------------------------------------- интеграция: рекрутеры

SCAM_RECRUITER_VACANCY = (
    "Менеджер по продажам в команду\n"
    "Необходимо внести депозит 3000 руб перед началом работы.\n"
    "Гарантированный доход, обучение за неделю.\n"
    "Отклик: @scam_hr"
)


class TestRecruiterScamFilter:
    async def test_quick_text_scam_refused(self, env, sessions):
        """Текст целиком: скам-вакансия не вставляется, рекрутер получает
        VAC_SCAM_REFUSED, дневной лимит не тратится."""
        await _mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/post", 42)))
        await feed(env, upd(2, callback_query=cbq("vmode:text", 42)))
        await feed(env, upd(3, message=msg(SCAM_RECRUITER_VACANCY, 42)))
        await feed(env, upd(4, callback_query=cbq("vp:go", 42)))
        assert any(texts.VAC_SCAM_REFUSED in t
                   for t in tgmock.sent_texts(env.main_bot))
        async with env.sessions() as s:
            assert await s.scalar(
                select(func.count()).select_from(Vacancy)) == 0
        # лимит не потрачен: та же чистая вакансия проходит сразу
        await feed(env, upd(5, message=msg("/post", 42)))
        await feed(env, upd(6, callback_query=cbq("vmode:text", 42)))
        await feed(env, upd(7, message=msg(
            "Senior Python Developer в Acme\nУдалённо, 3000-5000$.\n"
            "Опыт от 3 лет, FastAPI, PostgreSQL, тесты и ревью.\n"
            "Оформление, оплачиваемый отпуск.\nОтклик: @quick_hr", 42)))
        await feed(env, upd(8, callback_query=cbq("vp:go", 42)))
        assert any(texts.VAC_SUBMITTED in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_step_by_step_scam_refused(self, env, sessions):
        """Пошаговый визард (_submit_vacancy) — тот же порог."""
        await _mk_recruiter(sessions)
        await feed(env, upd(1, message=msg("/post", 42)))
        await feed(env, upd(2, callback_query=cbq("vmode:steps", 42)))
        await feed(env, upd(3, message=msg("Менеджер по продажам", 42)))
        await feed(env, upd(4, message=msg("Acme Ltd", 42)))
        await feed(env, upd(5, message=msg("/skip", 42)))          # зарплата
        await feed(env, upd(6, message=msg("/skip", 42)))          # локация
        await feed(env, upd(7, callback_query=cbq("vfm:Remote", 42)))
        await feed(env, upd(8, callback_query=cbq("vlv:skip", 42)))
        await feed(env, upd(9, message=msg(
            "Необходимо внести депозит 3000 руб перед началом работы. "
            "Гарантированный доход каждый день, выплаты без задержек, "
            "обучение с нуля за неделю, поддержка куратора.", 42)))
        await feed(env, upd(10, message=msg("@scam_hr", 42)))      # контакт
        assert any(texts.VAC_SCAM_REFUSED in t
                   for t in tgmock.sent_texts(env.main_bot))
        async with env.sessions() as s:
            assert await s.scalar(
                select(func.count()).select_from(Vacancy)) == 0


# ---------------------------------------------------------------- интеграция: карточка модерации

class TestModerationCardFlag:
    async def test_flagged_card_warns_moderator(self, session):
        """score 2–3 (ниже порога блокировки) — в карточке предупреждение."""
        v = await repo.insert_parsed_vacancy(session, _pv_with_description(
            "Инвест-менеджер",
            "Пассивный доход для каждого партнёра, обучение бесплатно."))
        assert SCAM_FLAG_SCORE <= scam_check(
            f"{v.title}\n{v.description}").score < SCAM_BLOCK_SCORE
        card = await render_moderation_card(v)
        assert "Возможный скам" in card
        assert "пассивный доход" in card

    async def test_clean_card_has_no_warning(self, session):
        from tests.test_repo import make_pv

        v = await repo.insert_parsed_vacancy(session, make_pv())
        card = await render_moderation_card(v)
        assert "Возможный скам" not in card


def _pv_with_description(title: str, description: str):
    """Вакансия с заданным описанием (scam-баллы считаются по title+description)."""
    from tests.test_repo import make_pv

    pv = make_pv(title=title)
    pv.description = description
    return pv
