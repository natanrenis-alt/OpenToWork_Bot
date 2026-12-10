"""F3: вакансии закрываются, если пост канала отредактировали на «закрыто».

Раньше вакансия из канала жила в БД до TTL (3 недели) независимо от того,
что автор закрыл её — кандидаты продолжали получать мёртвую вакансию.
Теперь channels_pass на каждом проходе сканирует СТАРЫЕ посты (id ≤ курсора,
t.me/s отдаёт текущее содержимое с тем же id) на маркеры закрытия и
переводит совпавшие approved-вакансии в статус closed. Новые посты (id >
курсора) не сканируются — чтобы «вакансия закрывается 30 декабря» в свежем
посте не закрыла только что вставленную вакансию.
"""
from app import repo
from app.models import utcnow
from tests.test_repo import make_pv
from tests.test_spec_e import VACANCY_POST, make_worker
from worker.main import CLOSED_MARKERS, post_is_closed

CH = "edit_jobs"
CLOSED_TEXT = "Вакансия закрыта! Спасибо всем, кто откликнулся."


def _post(pid: int, text: str) -> dict:
    return {"id": pid, "created_at": utcnow().isoformat()[:19], "text": text}


async def _channel(s, cursor: int) -> None:
    await repo.add_channel(s, CH)
    await repo.set_channel_cursor(s, CH, cursor)
    await s.commit()


async def _approved_vac(s, ext: str) -> int:
    v = await repo.insert_parsed_vacancy(s, make_pv(external_id=ext))
    await repo.decide_vacancy(s, v.id, True, 1)
    await s.commit()
    return v.id


def _worker(cfg, posts: list[dict]):
    return make_worker(cfg, {CH: posts})


class TestPostIsClosed:
    def test_markers_match(self):
        assert post_is_closed("Вакансия закрыта!!!")
        assert post_is_closed("Вакансия заполнена, спасибо")
        assert post_is_closed("позиция ЗАКРЫТА")
        assert post_is_closed("Уже не актуальна")
        assert post_is_closed("vacancy filled")
        assert post_is_closed("Position CLOSED")

    def test_markers_do_not_match_open_phrasing(self):
        assert not post_is_closed(VACANCY_POST["text"])
        # дедлайн внутри открытой вакансии — не закрытие
        assert not post_is_closed("Вакансия закрывается 30 декабря")
        assert not post_is_closed("Актуальные вакансии недели")

    def test_all_markers_lowercase_safe(self):
        for m in CLOSED_MARKERS:
            assert m == m.lower(), m


class TestChannelsPassClosesEdited:
    async def test_edited_old_post_closes_vacancy(self, cfg, sessions):
        async with sessions() as s:
            await _channel(s, cursor=5)
            vid = await _approved_vac(s, f"tg:{CH}/5")
        worker = _worker(cfg, [_post(5, CLOSED_TEXT)])
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "closed"

    async def test_pending_not_closed_by_marker(self, cfg, sessions):
        """pending ещё не публиковалась: маркер её не трогает."""
        async with sessions() as s:
            await _channel(s, cursor=5)
            v = await repo.insert_parsed_vacancy(
                s, make_pv(external_id=f"tg:{CH}/5"))
            await s.commit()
        worker = _worker(cfg, [_post(5, CLOSED_TEXT)])
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            v2 = await repo.get_vacancy(s, v.id)
            assert v2.status == "pending"

    async def test_new_post_with_marker_not_scanned(self, cfg, sessions):
        """Новый пост (id > курсора) не сканируется на закрытие: только что
        вставленная вакансия не закрывается фразой «вакансия закрыта» в том
        же посте."""
        async with sessions() as s:
            await _channel(s, cursor=5)
            vid = await _approved_vac(s, f"tg:{CH}/6")
        worker = _worker(cfg, [_post(6, CLOSED_TEXT)])
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"

    async def test_closed_vacancy_leaves_week_feed(self, cfg, sessions):
        """Закрытая вакансия выпадает из ленты «Вакансии за неделю»
        (все выборки фильтруют status == approved)."""
        async with sessions() as s:
            await _channel(s, cursor=5)
            vid = await _approved_vac(s, f"tg:{CH}/5")
        worker = _worker(cfg, [_post(5, CLOSED_TEXT)])
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            await repo.upsert_user(s, 42, "u42")
            cand = await repo.set_candidate(
                s, 42, display_name="C", title="Python Dev", about="x",
                roles=["python"], levels=["senior"], frequency="daily")
            vacs, total = await repo.week_vacancies(s, cand, limit=10)
            assert vid not in [x.id for x in vacs]
            assert total == 0

    async def test_old_post_without_marker_no_op(self, cfg, sessions):
        """Старый пост без маркеров ничего не закрывает (обычный проход)."""
        async with sessions() as s:
            await _channel(s, cursor=5)
            vid = await _approved_vac(s, f"tg:{CH}/5")
        worker = _worker(cfg, [_post(5, VACANCY_POST["text"])])
        async with sessions() as s:
            await worker.channels_pass(s)
        async with sessions() as s:
            v = await repo.get_vacancy(s, vid)
            assert v.status == "approved"


# ------------------------------------------------------------------ end
