"""v1.9 T6: быстрый путь в визарде кандидата.

На шаге CV рядом с «Пропустить» появилась кнопка «⏩ Пропустить CV,
ссылки и фото» — кто не хочет возиться с файлами, попадает сразу к
выбору ролей; профиль доходит до конца и сохраняется без CV/ссылок/фото.
"""
from aiogram.methods import SendMessage

from app import repo, texts
from app.handlers.candidate import CandW
from tests.conftest import feed, get_state
from tests.tgmock import cbq, msg, upd
from tests.test_block_a import ABOUT


async def _to_cv_step(env, uid=42):
    """Визард до шага CV включительно (состояние CandW.cv)."""
    await feed(env, upd(1, callback_query=cbq("role:cand", uid)))
    await feed(env, upd(2, callback_query=cbq("cand_consent:yes", uid)))
    await feed(env, upd(3, message=msg("Анна", uid, 3)))
    await feed(env, upd(4, message=msg("Python Developer", uid, 4)))
    await feed(env, upd(5, message=msg(ABOUT, uid, 5)))


def _cv_msg_datas(env) -> list[set[str]]:
    """callback_data кнопок каждого сообщения с текстом CAND_CV."""
    out = []
    for c in env.main_bot.session.calls:
        if isinstance(c, SendMessage) and c.text == texts.CAND_CV:
            datas: set[str] = set()
            if c.reply_markup:
                for row in c.reply_markup.inline_keyboard:
                    for b in row:
                        if b.callback_data:
                            datas.add(b.callback_data)
            out.append(datas)
    return out


class TestCvStepKeyboard:
    async def test_both_buttons_after_about(self, env):
        """После «о себе» шаг CV несёт обе кнопки."""
        await _to_cv_step(env)
        msgs = _cv_msg_datas(env)
        assert msgs, "сообщение CAND_CV не пришло"
        assert {"skip:cand_cv", "skip:cand_optional"} <= msgs[-1]

    async def test_skip_optional_moves_to_roles(self, env):
        """Быстрый путь — сразу выбор ролей, мимо links/photo."""
        await _to_cv_step(env)
        await feed(env, upd(6, callback_query=cbq("skip:cand_optional", 42)))
        assert await get_state(env, 42) == CandW.roles.state
        assert texts.CAND_ROLES in [c.text for c in env.main_bot.session.calls
                                    if isinstance(c, SendMessage)]
        # вопросы про ссылки и фото пропущены
        sent = [c.text for c in env.main_bot.session.calls
                if isinstance(c, SendMessage)]
        assert texts.CAND_LINKS not in sent
        assert texts.CAND_PHOTO not in sent


class TestFastPathProfileSaved:
    async def test_profile_without_cv_links_photo(self, env, sessions):
        """Профиль доходит до конца визарда и пишется без медиа."""
        await _to_cv_step(env)
        await feed(env, upd(6, callback_query=cbq("skip:cand_optional", 42)))
        await feed(env, upd(7, callback_query=cbq("cr:python:0", 42)))
        await feed(env, upd(8, callback_query=cbq("crdone", 42)))
        await feed(env, upd(9, callback_query=cbq("lv:middle", 42)))
        await feed(env, upd(10, callback_query=cbq("lvdone", 42)))
        await feed(env, upd(11, message=msg("Россия", 42, 11)))
        await feed(env, upd(12, callback_query=cbq("fq:daily", 42)))
        async with sessions() as s:
            cand = await repo.get_candidate(s, 42)
            assert cand is not None
            assert cand.cv_file_id == ""
            assert cand.links == ""
            assert cand.photo_file_id == ""
            assert cand.roles == ["python"]
            assert cand.frequency == "daily"
