"""Контур кандидата: визард профиля, лента вакансий за неделю, лайки/репорты."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Document, Message

from app import repo, texts
from app.distribution import (
    Ctx, deliver_digest_page, send_vacancy_card, vacancy_like_state,
)
from app.handlers.filters import TEXT, TEXT_OR_SKIP
from app.keyboards import (
    REPORT_REASONS, digest_more_kb, freq_kb, pager_kb, report_action_kb,
    report_reasons_kb, role_choice_kb, roles_kb, skip_kb, vacancy_full_kb,
)

log = logging.getLogger("otw.candidate")

router = Router(name="candidate")

CV_MAX_BYTES = 15 * 1024 * 1024
ABOUT_MIN_CHARS = 100


class CandW(StatesGroup):
    name = State()
    title = State()
    about = State()
    cv = State()
    links = State()
    photo = State()
    roles = State()
    levels = State()
    country = State()
    freq = State()
    roles_edit = State()
    levels_edit = State()


# ---------------------------------------------------------------- визард


@router.message(CandW.name, TEXT)
async def w_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:120])
    await state.set_state(CandW.title)
    await m.answer(texts.CAND_TITLE)


@router.message(CandW.name)
async def w_name_invalid(m: Message):
    """Неподходящий тип (фото/файл) — подсказка, а не тишина (P0-2)."""
    await m.answer(texts.NEED_TEXT)


@router.message(CandW.title, TEXT)
async def w_title(m: Message, state: FSMContext):
    await state.update_data(title=m.text.strip()[:120])
    await state.set_state(CandW.about)
    await m.answer(texts.CAND_ABOUT)


@router.message(CandW.title)
async def w_title_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(CandW.about, TEXT)
async def w_about(m: Message, state: FSMContext):
    if len(m.text.strip()) < ABOUT_MIN_CHARS:
        await m.answer(
            f"Слишком коротко: {len(m.text.strip())} символов из {ABOUT_MIN_CHARS}. "
            "Расскажите чуть подробнее — опыт, стек, чего хотите.")
        return
    await state.update_data(about=m.text.strip()[:4000])
    await state.set_state(CandW.cv)
    await m.answer(texts.CAND_CV)


@router.message(CandW.about)
async def w_about_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def _download(bot: Bot, file_id: str) -> bytes | None:
    """Байты файла через Bot API (лимит 20 МБ — CV/фото меньше)."""
    try:
        f = await bot.get_file(file_id)
        if not f.file_path:
            return None
        buf = await bot.download_file(f.file_path)
        return buf.read() if buf else None
    except Exception as e:  # noqa: BLE001
        log.warning("Скачивание файла не удалось: %s", e)
        return None


# ---------------------------------------------------------------- файлы визарда

_WIZARD_FILE_KEYS = ("cv", "photo")


def _wizard_file_path(ctx: Ctx, key: str) -> Path:
    """Путь временного файла визарда в cfg.files_dir."""
    directory = Path(ctx.cfg.files_dir)
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{key}_{uuid.uuid4().hex}.bin"


def read_wizard_blob(data: dict, key: str) -> bytes | None:
    """Байты временного файла визарда (нет файла — None)."""
    path = str(data.get(f"{key}_path") or "")
    if not path:
        return None
    try:
        return Path(path).read_bytes()
    except OSError:
        return None


def purge_wizard_files(data: dict) -> None:
    """Удалить временные файлы визарда (при сбросе FSM/сохранении профиля)."""
    for key in _WIZARD_FILE_KEYS:
        path = str(data.get(f"{key}_path") or "")
        if not path:
            continue
        with contextlib.suppress(OSError):
            Path(path).unlink(missing_ok=True)


@router.message(CandW.cv, F.document)
async def w_cv(m: Message, state: FSMContext, ctx: Ctx):
    doc: Document = m.document
    if (doc.file_size or 0) > CV_MAX_BYTES:
        await m.answer("Файл больше 15 МБ — пришлите, пожалуйста, полегче.")
        return
    data = await bot_download_to_state(ctx, m, state, "cv", doc.file_id)
    if data is None:
        await m.answer("Не удалось скачать файл — попробуйте ещё раз.")
        return
    await state.update_data(cv_file_name=(doc.file_name or "cv.pdf")[:250])
    await state.set_state(CandW.links)
    await m.answer(texts.CAND_LINKS)


async def bot_download_to_state(ctx: Ctx, m: Message, state: FSMContext,
                                key: str, file_id: str):
    """Скачать файл и приложить к визарду.

    Байты — на диск, в FSM только путь: блобы до 15 МБ в FSM-данных раздувают
    память и не сериализуются в JSON-хранилище (DbStorage).
    """
    blob = await _download(ctx.bot, file_id)
    if blob is None:
        return None
    path = _wizard_file_path(ctx, key)
    path.write_bytes(blob)
    data = await state.get_data()
    data[f"{key}_path"] = str(path)
    data[f"{key}_file_id"] = file_id
    await state.set_data(data)
    return data


@router.message(CandW.cv)
async def w_cv_invalid(m: Message):
    await m.answer(texts.CAND_CV_INVALID)


@router.message(CandW.links, TEXT_OR_SKIP)
async def w_links(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    if text and not text.startswith("/skip"):
        await state.update_data(links=text[:500])
    await _go_photo(m, state)


@router.callback_query(CandW.links, F.data == "skip:cand_links")
async def skip_links(cb: CallbackQuery, state: FSMContext):
    """Кнопка «Пропустить» на шаге ссылок (/skip — алиас)."""
    await cb.answer()
    await _go_photo_cb(cb, state)


async def _go_photo(m: Message, state: FSMContext):
    await state.set_state(CandW.photo)
    await m.answer(texts.CAND_PHOTO, reply_markup=skip_kb("skip:cand_photo"))


async def _go_photo_cb(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CandW.photo)
    await cb.message.answer(texts.CAND_PHOTO, reply_markup=skip_kb("skip:cand_photo"))


@router.message(CandW.photo, F.photo)
async def w_photo(m: Message, state: FSMContext, ctx: Ctx):
    file_id = m.photo[-1].file_id
    data = await bot_download_to_state(ctx, m, state, "photo", file_id)
    if data is None:
        await m.answer("Фото не скачалось — пришлите ещё раз или /skip.")
        return
    await _after_photo(m, state)


@router.message(CandW.photo, F.video)
async def w_video(m: Message, state: FSMContext):
    await state.update_data(video_file_id=m.video.file_id)
    await _after_photo(m, state)


@router.message(CandW.photo, F.text.startswith("/skip"))
async def w_photo_skip(m: Message, state: FSMContext):
    await _after_photo(m, state)


@router.callback_query(CandW.photo, F.data == "skip:cand_photo")
async def skip_photo(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await _after_photo_cb(cb, state)


@router.message(CandW.photo)
async def w_photo_invalid(m: Message):
    await m.answer(texts.NEED_PHOTO)


async def _after_photo(m: Message, state: FSMContext):
    await state.set_state(CandW.roles)
    await state.update_data(sel_roles=[], sel_levels=[], page=0)
    await m.answer(texts.CAND_ROLES, reply_markup=roles_kb(0, set()))


async def _after_photo_cb(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CandW.roles)
    await state.update_data(sel_roles=[], sel_levels=[], page=0)
    await cb.message.answer(texts.CAND_ROLES, reply_markup=roles_kb(0, set()))


@router.message(CandW.country, TEXT)
async def w_country(m: Message, state: FSMContext):
    """Страна — в FSM. Профиль пишется в БД только после выбора периодичности,
    иначе недозаполненные анкеты с active=True уже попадали в рассылку."""
    await state.update_data(country=(m.text or "").strip()[:60])
    await state.set_state(CandW.freq)
    if not m.from_user.username:
        await m.answer(texts.CAND_NO_USERNAME)
    await m.answer(texts.CAND_FREQ, reply_markup=freq_kb())


@router.message(CandW.country)
async def w_country_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def save_candidate_from_state(ctx: Ctx, session, user, data: dict,
                                    frequency: str):
    """Собрать профиль кандидата из FSM-данных визарда (вызывается на fq:*).

    Фото/CV читаются с диска (времён визарда) и сразу чистятся.
    """
    cand = await repo.set_candidate(
        session, user.id,
        display_name=data.get("name", ""),
        title=data.get("title", ""),
        about=data.get("about", ""),
        country=data.get("country", ""),
        links=data.get("links", ""),
        contact=f"@{user.username}" if user.username else "",
        photo_blob=read_wizard_blob(data, "photo"),
        photo_file_id=data.get("photo_file_id", ""),
        video_file_id=data.get("video_file_id", ""),
        cv_blob=read_wizard_blob(data, "cv"),
        cv_file_id=data.get("cv_file_id", ""),
        cv_file_name=data.get("cv_file_name", ""),
        roles=data.get("sel_roles", []),
        levels=data.get("sel_levels", []),
        frequency=frequency,
    )
    purge_wizard_files(data)  # байты уже в профиле — временные файлы не нужны
    return cand


# ---------------------------------------------------------------- лента вакансий


async def show_vacancies(m: Message, ctx: Ctx, session, user_id: int,
                         offset: int = 0):
    cand = await repo.get_candidate(session, user_id)
    if not cand:
        await m.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())
        return
    vacs, total = await repo.week_vacancies(
        session, cand, limit=ctx.cfg.browse_page_size, offset=offset)
    if not vacs and offset == 0:
        await m.answer(texts.NO_VACANCIES)
        return
    seen = await repo.sent_ids(session, user_id, [v.id for v in vacs])
    for v in vacs:
        await send_vacancy_card(ctx.bot, session, user_id, v, user_id)
        if v.id not in seen:
            await repo.add_sent(session, user_id, v.id, "browse")
        await asyncio.sleep(ctx.cfg.send_delay)
    if offset + ctx.cfg.browse_page_size < total:
        await m.answer(
            f"Вакансий по вашему профилю за неделю: {total}",
            reply_markup=pager_kb("vac", offset, ctx.cfg.browse_page_size, total))
    elif offset:
        await m.answer("Это все вакансии за неделю по вашему профилю.")


@router.message(Command("vacancies"))
async def cmd_vacancies(m: Message, ctx: Ctx, session):
    await show_vacancies(m, ctx, session, m.from_user.id)


@router.callback_query(F.data.startswith("vac:"))
async def vac_page(cb: CallbackQuery, ctx: Ctx, session):
    offset = int(cb.data.split(":")[1])
    await cb.answer()
    await show_vacancies(cb.message, ctx, session, cb.from_user.id, offset)


# ---------------------------------------------------------------- дайджест


@router.callback_query(F.data.startswith("dgst:"))
async def digest_more(cb: CallbackQuery, ctx: Ctx, session):
    """Кнопка «Показать ещё N» из дайджеста (P0-5: остаток не теряется)."""
    _, mode = cb.data.split(":", 1)
    cand = await repo.get_candidate(session, cb.from_user.id)
    if cand is None:
        await cb.answer("Профиль не найден", show_alert=True)
        return
    await cb.answer()
    try:
        delivered, total = await deliver_digest_page(
            ctx, cb.from_user.id, mode, session)
    except TelegramForbiddenError:
        # пользователь заблокировал бота — помечен blocked, тишина без ошибки
        return
    if total > delivered:
        await cb.message.answer(
            f"⏳ В дайджесте ещё {total - delivered} вакансий",
            reply_markup=digest_more_kb(mode, total - delivered))
    else:
        # всё доставлено — можно закрывать окно дайджеста
        await repo.mark_digest_done(session, [cb.from_user.id])


# ---------------------------------------------------------------- лайки/репорты вакансий


@router.callback_query(F.data.startswith("like:v:"))
async def like_vacancy(cb: CallbackQuery, ctx: Ctx, session):
    vid = int(cb.data.split(":")[2])
    v = await repo.get_vacancy(session, vid)
    if v is None or v.status != "approved":
        await cb.answer(texts.VACANCY_UNAVAILABLE, show_alert=True)
        return
    liked, count = await repo.toggle_vacancy_like(session, cb.from_user.id, vid)
    await cb.answer(("❤️ " + str(count)) if liked else ("💔 Лайк убран"))
    try:
        await cb.message.edit_reply_markup(reply_markup=vacancy_full_kb(
            v.contact_url, v.contact_kind, v.id, count, liked))
    except Exception:  # noqa: BLE001 — сообщение могли удалить
        pass


@router.callback_query(F.data.startswith("report:v:"))
async def report_vacancy(cb: CallbackQuery, session):
    vid = int(cb.data.split(":")[2])
    v = await repo.get_vacancy(session, vid)
    if v is None or v.status != "approved":
        await cb.answer(texts.VACANCY_UNAVAILABLE, show_alert=True)
        return
    await cb.answer()
    await cb.message.edit_reply_markup(
        reply_markup=report_reasons_kb("v", vid))


@router.callback_query(F.data.startswith("repv:"))
async def repv_reason(cb: CallbackQuery, ctx: Ctx, session):
    _, vid_s, code = cb.data.split(":", 2)
    vid = int(vid_s)
    v = await repo.get_vacancy(session, vid)
    if v is None or v.status != "approved":
        await cb.answer(texts.VACANCY_UNAVAILABLE, show_alert=True)
        return
    reason = REPORT_REASONS.get(code, code)
    rep = await repo.add_vacancy_report(session, cb.from_user.id, vid, reason)
    if rep is None:
        # с этого пользователя на эту вакансию уже есть нерешённый репорт
        await cb.answer(texts.REPORT_DUP, show_alert=True)
        return
    # авто-скрытие: нерешённых жалоб от разных людей больше порога (0 — выкл)
    threshold = ctx.cfg.report_autohide_threshold
    reporters = (await repo.unresolved_vacancy_reporters(session, vid)
                 if threshold > 0 else 0)
    if threshold > 0 and reporters >= threshold:
        v.status = "rejected"
        v.rejection_note = "авто: жалобы"
        await _alert_autohidden(ctx, vid, reporters, threshold)
    likes, liked = await vacancy_like_state(session, vid, cb.from_user.id)
    try:
        await cb.message.edit_reply_markup(reply_markup=vacancy_full_kb(
            v.contact_url, v.contact_kind, v.id, likes, liked))
    except Exception:  # noqa: BLE001
        pass
    await cb.answer(texts.REPORT_THANKS, show_alert=False)
    # алерт админу в предложку: id репорта + кнопки «скрыть/отклонить»
    try:
        from aiogram import html
        await ctx.admin_bot.send_message(
            ctx.cfg.admin_chat_id,
            texts.ALERT_NEW_REPORT.format(
                rid=rep.id, reporter=f"@{cb.from_user.username or cb.from_user.id}",
                target="вакансия",
                reason=html.quote(reason),
                card=f"<b>{html.quote(v.title)}</b>\n"
                     f"источник: {html.quote(v.source)}"),
            parse_mode="HTML",
            reply_markup=report_action_kb("v", rep.id))
    except Exception as e:  # noqa: BLE001
        log.warning("Алерт о репорте не ушёл: %s", e)


async def _alert_autohidden(ctx: Ctx, vacancy_id: int, reporters: int,
                            threshold: int) -> None:
    """«Вакансия скрыта автоматически» — админу в предложку."""
    try:
        await ctx.admin_bot.send_message(
            ctx.cfg.admin_chat_id,
            texts.ALERT_AUTOHIDDEN.format(vid=vacancy_id, n=reporters,
                                          threshold=threshold),
            parse_mode="HTML")
    except Exception as e:  # noqa: BLE001
        log.warning("Алерт об авто-скрытии не ушёл: %s", e)
