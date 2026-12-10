"""v1.9 T1: кнопка «Пропустить» на шаге «Ссылки» визарда кандидата.

Текст CAND_LINKS обещает «Можно пропустить кнопкой ниже», обработчик
skip:cand_links существует, но кнопка нигде не показывалась — во всех
трёх путях прихода на шаг (загрузка CV, /skip, кнопка skip:cand_cv)
сообщение уходило без клавиатуры. Теперь кнопка есть везде.
"""
from aiogram.methods import SendMessage

from app import texts
from app.handlers.candidate import CandW
from tests.conftest import feed, get_state
from tests.tgmock import cbq, doc_msg, msg, upd
from tests.test_block_a import ABOUT


async def _to_cv_step(env, uid=42):
    """Визард до шага CV включительно (состояние CandW.cv)."""
    await feed(env, upd(1, callback_query=cbq("role:cand", uid)))
    await feed(env, upd(2, callback_query=cbq("cand_consent:yes", uid)))
    await feed(env, upd(3, message=msg("Анна", uid, 3)))
    await feed(env, upd(4, message=msg("Python Developer", uid, 4)))
    await feed(env, upd(5, message=msg(ABOUT, uid, 5)))


def _links_msg_datas(env) -> list[set[str]]:
    """callback_data кнопок каждого сообщения с текстом CAND_LINKS."""
    out = []
    for c in env.main_bot.session.calls:
        if isinstance(c, SendMessage) and c.text == texts.CAND_LINKS:
            datas: set[str] = set()
            if c.reply_markup:
                for row in c.reply_markup.inline_keyboard:
                    for b in row:
                        if b.callback_data:
                            datas.add(b.callback_data)
            out.append(datas)
    return out


class TestLinksSkipButton:
    async def test_button_after_cv_upload(self, env):
        """Путь 1: загрузили CV документом — вопрос о ссылках с кнопкой."""
        await _to_cv_step(env)
        await feed(env, upd(6, message=doc_msg(42, 6)))
        msgs = _links_msg_datas(env)
        assert msgs, "сообщение CAND_LINKS не пришло"
        assert "skip:cand_links" in msgs[-1]

    async def test_button_after_skip_command(self, env):
        """Путь 2: /skip на шаге CV — вопрос о ссылках с кнопкой."""
        await _to_cv_step(env)
        await feed(env, upd(6, message=msg("/skip", 42, 6)))
        msgs = _links_msg_datas(env)
        assert msgs, "сообщение CAND_LINKS не пришло"
        assert "skip:cand_links" in msgs[-1]

    async def test_button_after_skip_cv_callback(self, env):
        """Путь 3: кнопка skip:cand_cv — вопрос о ссылках с кнопкой."""
        await _to_cv_step(env)
        await feed(env, upd(6, callback_query=cbq("skip:cand_cv", 42)))
        msgs = _links_msg_datas(env)
        assert msgs, "сообщение CAND_LINKS не пришло"
        assert "skip:cand_links" in msgs[-1]

    async def test_click_moves_to_photo(self, env):
        """Нажатие кнопки переводит в состояние CandW.photo."""
        await _to_cv_step(env)
        await feed(env, upd(6, callback_query=cbq("skip:cand_cv", 42)))
        await feed(env, upd(7, callback_query=cbq("skip:cand_links", 42)))
        assert await get_state(env, 42) == CandW.photo.state
