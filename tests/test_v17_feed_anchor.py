"""v1.7 T5: пагинация «Вакансии за неделю» без дублей и пропусков.

Раньше страницы листались по offset по живому списку: если между
страницами модератор одобрял новую вакансию, она вставала в начало
выдачи — и последняя карточка предыдущей страницы повторялась на
следующей. Теперь каждая выдача фиксируется anchor'ом (unix-секунды
UTC): все страницы кнопки «Ещё ›» листают один и тот же срез
(approved_at <= anchor), callback вырос до vac:<offset>:<anchor>
(старые кнопки vac:<offset> и меню vac:0 продолжают работать).
"""
from datetime import timedelta

from app import repo
from app.keyboards import pager_kb
from app.models import utcnow
from tests import tgmock
from tests.conftest import feed
from tests.tgmock import cbq, msg, upd
from tests.test_repo import make_pv

UID = 42
PAGE = 5  # BROWSE_PAGE_SIZE по умолчанию


async def _seed_candidate(s) -> None:
    await repo.upsert_user(s, UID, "u42")
    await repo.set_candidate(s, UID, display_name="C", title="Python Dev",
                             about="x", roles=["python"], levels=["senior"],
                             frequency="instant")


async def _approved(s, ext: str, *, backdate: bool = True) -> None:
    """Вакансия одобрена. backdate: срез ленты — целые секунды anchor'а
    (approved_at <= utcfromtimestamp(anchor)), поэтому стартовые вакансии
    засеваем с запасом в 2 секунды — как «давно одобренные»."""
    v = await repo.insert_parsed_vacancy(s, make_pv(external_id=ext))
    await repo.decide_vacancy(s, v.id, True, 1)
    if backdate:
        v.approved_at = utcnow() - timedelta(seconds=2)


def _shown_exts(env) -> set[str]:
    """Внешние id вакансий, чьи карточки уже отправлены (title карточки
    содержит external_id — так их различаем)."""
    shown: set[str] = set()
    for t in tgmock.sent_texts(env.main_bot):
        for part in t.replace("<b>", " ").replace("</b>", " ").split():
            if part.startswith("tg:t5/"):
                shown.add(part)
    return shown


def _more_button(env) -> str:
    """callback_data кнопки «Ещё ›» последнего сообщения с пагинацией."""
    for markup in reversed(tgmock.sent_markups(env.main_bot)):
        for row in markup.inline_keyboard:
            for btn in row:
                if btn.text == "Ещё ›":
                    return btn.callback_data
    raise AssertionError("кнопка «Ещё ›» не найдена")


class TestFeedAnchor:
    async def test_anchor_keeps_pages_stable(self, env, sessions):
        """12 подходящих вакансий: страница 0 → «Ещё ›» с anchor; новая
        одобренная вакансия не меняет вторую страницу (без дублей) и
        total; старый формат vac:<offset> работает."""
        async with sessions() as s:
            await _seed_candidate(s)
            for i in range(12):
                await _approved(s, f"tg:t5/{i}")
            await s.commit()

        await feed(env, upd(1, message=msg("/vacancies", UID)))
        page0 = _shown_exts(env)
        assert len(page0) == PAGE
        assert any("Вакансий по вашему профилю за неделю: 12" in t
                   for t in tgmock.sent_texts(env.main_bot))

        more = _more_button(env)
        parts = more.split(":")
        assert parts[0] == "vac" and parts[1] == "5" and parts[2].isdigit()
        assert len(more.encode()) <= 64  # лимит callback_data Telegram

        # между страницами модератор одобряет 13-ю подходящую вакансию
        # (после фиксации среза — без backdate, как в реальности)
        async with sessions() as s:
            await _approved(s, "tg:t5/new", backdate=False)
            await s.commit()

        # страница 1 по кнопке «Ещё ›» (со старым anchor)
        await feed(env, upd(2, callback_query=cbq(more, UID)))
        page1 = _shown_exts(env) - page0
        assert len(page1) == PAGE               # страница полная
        assert page1.isdisjoint(page0)          # дублей нет
        assert "tg:t5/new" not in page1         # срез не пропустил новую наверх
        # total в сообщении не изменился — срез стабильный
        assert any("Вакансий по вашему профилю за неделю: 12" in t
                   for t in tgmock.sent_texts(env.main_bot))
        # «Ещё ›» всё ещё ведёт дальше по срезу (offset 10)
        more2 = _more_button(env)
        assert more2.startswith("vac:10:")

        # старый формат vac:<offset> — работает (живой список, anchor=сейчас)
        n_before = len(_shown_exts(env))
        await feed(env, upd(3, callback_query=cbq("vac:10", UID)))
        assert len(_shown_exts(env)) > n_before
        assert any("Это все вакансии за неделю по вашему профилю." in t
                   for t in tgmock.sent_texts(env.main_bot))

    async def test_menu_button_vac_zero_still_works(self, env, sessions):
        """Кнопка меню vac:0 (без anchor) открывает первую страницу."""
        async with sessions() as s:
            await _seed_candidate(s)
            for i in range(3):
                await _approved(s, f"tg:t5/{i}")
            await s.commit()
        await feed(env, upd(1, callback_query=cbq("vac:0", UID)))
        assert len(_shown_exts(env)) == 3

    async def test_invalid_offset_answered_silently(self, env, sessions):
        """Невалидные числа в callback — тихий cb.answer, без исключения."""
        async with sessions() as s:
            await _seed_candidate(s)
            await s.commit()
        for bad in ("vac:abc", "vac:5:xyz"):
            await feed(env, upd(1, callback_query=cbq(bad, UID)))
        # хендлер не упал — ошибочных подсказок не рассылалось
        assert not any("Что-то пошло не так" in t
                       for t in tgmock.sent_texts(env.main_bot))

    def test_callback_data_fits_telegram_limit(self):
        """Даже длинный anchor (unix-секунды, 10 цифр) влезает в 64 байта."""
        kb = pager_kb("vac", 15, PAGE, 100,
                      suffix=f":{int(utcnow().timestamp())}")
        for row in kb.inline_keyboard:
            for btn in row:
                assert len(btn.callback_data.encode()) <= 64, btn.callback_data
