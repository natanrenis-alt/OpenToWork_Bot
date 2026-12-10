"""v1.8 T5: причины пропуска постов каналов — видны админу.

В channels_pass помимо skipped копится Counter reasons (old /
not_vacancy / lang / scam / no_contact / dup / error); run_once кладёт
его в пульс worker_last_stats.reasons (kv.value расширен до 512), а
админ-статистика показывает строку «Пропуски: …». Значение skipped и
сигнатура возврата (inserted, skipped) не изменились.
"""
import json
from dataclasses import replace

from app import repo
from app.handlers.admin import render_stats
from app.models import utcnow
from tests.test_spec_e import VACANCY_POST, make_worker


def _post(pid: int, text: str) -> dict:
    return {"id": pid, "created_at": utcnow().isoformat()[:19], "text": text}


async def _seed(sessions, name="t5_jobs", cursor=100):
    async with sessions() as s:
        await repo.add_channel(s, name)
        await repo.set_channel_cursor(s, name, cursor)
        await s.commit()


class TestPassReasons:
    async def test_five_posts_mixed_reasons(self, cfg, sessions):
        """Пять постов разных типов: счётчики причин точны в _pass_reasons,
        в KV, а skipped равен их сумме. Язык — отдельная причина: cfg
        с VACANCY_LANGS=ru (по умолчанию ru,en английский пропускает)."""
        posts = [
            # вакансия с контактом — берём
            _post(101, "Senior Python Developer\nУдалённо, 3000-5000$.\n"
                       "Опыт от 3 лет, Django. Отклик: @hr_one"),
            # не вакансия (приветствие без признаков)
            _post(102, "Всем привет, спасибо что вы с нами! Хорошего дня"),
            # старьё
            {"id": 103, "created_at": "2020-01-01T00:00:00+00:00",
             "text": "Middle QA\nМосква, 2000$\nПисать: @qa_hr_old"},
            # английский язык — не разрешён (VACANCY_LANGS=ru)
            _post(104, "Senior Sales Manager needed urgently in office. "
                       "Great salary and bonus. Contact @en_hr"),
            # вакансия без контакта
            _post(105, "Продакт-менеджер в iGaming, удалённо, "
                       "зарплата обсуждается, опыт от 2 лет, обязанности "
                       "и требования обсудим на созвоне"),
        ]
        await _seed(sessions)
        w = make_worker(replace(cfg, vacancy_langs=("ru",)),
                        {"t5_jobs": posts})
        async with sessions() as s:
            inserted, skipped = await w.channels_pass(s)
            await s.commit()

        assert inserted == 1
        assert skipped == 4
        reasons = dict(w._pass_reasons)
        assert reasons.get("not_vacancy") == 1
        assert reasons.get("old") == 1
        assert reasons.get("lang") == 1
        assert reasons.get("no_contact") == 1
        assert reasons.get("dup") is None
        assert reasons.get("scam") is None
        assert reasons.get("error") is None
        # skipped — сумма причин
        assert skipped == sum(reasons.values())

    async def test_dup_reason(self, cfg, sessions):
        """Пост с тем же содержимым, что уже в базе, — dup (None из insert)."""
        await _seed(sessions, cursor=200)
        # пост 201 уже вставлен (курсор 200 < 201 — вставки не было);
        # вставляем пост 201 руками через первый проход
        w = make_worker(cfg, {"t5_jobs": [
            _post(201, VACANCY_POST["text"] + "\nДубль-тест")]})
        async with sessions() as s:
            await w.channels_pass(s)   # вставка поста 201
            await s.commit()
        assert w._pass_reasons == {}
        # пост 202 с тем же текстом — дубль по fingerprint
        w2 = make_worker(cfg, {"t5_jobs": [
            _post(202, VACANCY_POST["text"] + "\nДубль-тест")]})
        async with sessions() as s:
            inserted, skipped = await w2.channels_pass(s)
            await s.commit()
        assert inserted == 0 and skipped == 1
        assert w2._pass_reasons.get("dup") == 1

    async def test_scam_reason(self, cfg, sessions):
        await _seed(sessions, cursor=300)
        w = make_worker(cfg, {"t5_jobs": [
            _post(301, "Требуется менеджер, удалённая работа. Лёгкие "
                       "деньги, дропы и обнал, предоплата 100%. Опыт от "
                       "1 года. Зарплата от 3000$. Писать @scam_hr")]})
        async with sessions() as s:
            inserted, skipped = await w.channels_pass(s)
            await s.commit()
        assert inserted == 0 and skipped == 1
        assert w._pass_reasons.get("scam") == 1

    async def test_error_reason(self, cfg, sessions, monkeypatch):
        """Исключение в обработке поста — причина error (v1.7 T2 + T5)."""
        import worker.main as wmain

        await _seed(sessions, cursor=400)
        w = make_worker(cfg, {"t5_jobs": [_post(401, VACANCY_POST["text"])]})
        orig = wmain.parse_vacancy_text
        monkeypatch.setattr(
            wmain, "parse_vacancy_text",
            lambda text, **kw: (_ for _ in ()).throw(RuntimeError("boom"))
            if kw.get("external_id") == "tg:t5_jobs/401" else orig(text, **kw))
        async with sessions() as s:
            inserted, skipped = await w.channels_pass(s)
            await s.commit()
        assert inserted == 0 and skipped == 1
        assert w._pass_reasons.get("error") == 1


class TestReasonsInPulse:
    async def test_run_once_puts_reasons_into_kv(self, cfg, sessions):
        """run_once пишет reasons в worker_last_stats; skipped — сумма причин."""
        posts = [
            _post(501, "Всем привет, спасибо что вы с нами! Хорошего дня"),
            _post(502, "Продакт-менеджер в iGaming, удалённо, "
                       "зарплата обсуждается, опыт от 2 лет, обязанности "
                       "и требования обсудим на созвоне"),
        ]
        await _seed(sessions, cursor=500)
        w = make_worker(cfg, {"t5_jobs": posts})
        stats = await w.run_once()

        assert stats["reasons"] == {"not_vacancy": 1, "no_contact": 1}
        assert stats["skipped"] == sum(stats["reasons"].values()) == 2
        async with sessions() as s:
            raw = await repo.kv_get(s, "worker_last_stats")
        parsed = json.loads(raw)
        assert parsed["reasons"] == {"not_vacancy": 1, "no_contact": 1}
        assert parsed["skipped"] == 2
        assert len(raw) < 512

    async def test_clean_pass_empty_reasons(self, cfg, sessions):
        await _seed(sessions, cursor=600)
        w = make_worker(cfg, {"t5_jobs": [
            _post(601, VACANCY_POST["text"] + " Чистый проход")]})
        stats = await w.run_once()
        assert stats["reasons"] == {}
        assert stats["skipped"] == 0


class TestAdminStatsReasons:
    async def test_admin_stats_parses_reasons(self, sessions):
        async with sessions() as s:
            await repo.kv_set(s, "worker_heartbeat",
                              utcnow().replace(tzinfo=None).isoformat())
            await repo.kv_set(s, "worker_last_stats", json.dumps({
                "channels": 3, "hirify": 1, "skipped": 7, "errors": 0,
                "reasons": {"old": 3, "no_contact": 2, "lang": 1,
                            "dup": 1}}))
            await s.commit()
            stats = await repo.admin_stats(s)
        assert stats["worker_reasons"] == {
            "old": 3, "no_contact": 2, "lang": 1, "dup": 1}

    async def test_admin_stats_old_pulse_without_reasons(self, sessions):
        """Старый пульс без reasons — пустой словарь, рендер без строки."""
        async with sessions() as s:
            await repo.kv_set(s, "worker_heartbeat",
                              utcnow().replace(tzinfo=None).isoformat())
            await repo.kv_set(s, "worker_last_stats",
                              json.dumps({"channels": 1, "skipped": 0}))
            await s.commit()
            stats = await repo.admin_stats(s)
        assert stats["worker_reasons"] == {}

    def test_render_stats_shows_skip_line(self):
        base = {"users": 1, "users_new_24h": 0, "users_new_7d": 0,
                "verified": 1, "blocked": 0, "banned": 0,
                "candidates": 0, "candidates_off": 0,
                "recruiters": 0, "recruiters_off": 0,
                "vac_approved": 0, "vac_pending": 0, "vac_rejected": 0,
                "sent_24h": 0, "sent_by_via": {}, "vac_likes": 0,
                "likes_24h": 0, "resume_likes": 0, "reports": 0,
                "channels": 0, "worker_min_ago": 5, "worker_inserted": 3,
                "worker_errors": 0}
        text = render_stats({**base, "worker_reasons": {
            "no_contact": 4, "not_vacancy": 2, "lang": 1, "scam": 0,
            "dup": 3, "old": 5}})
        assert ("Пропуски: нет контакта 4 · не вакансия 2 · язык 1 · "
                "скам 0 · дубль 3 · старьё 5") in text
        # без причин (старый пульс) строки нет
        text2 = render_stats({**base, "worker_reasons": {}})
        assert "Пропуски:" not in text2
