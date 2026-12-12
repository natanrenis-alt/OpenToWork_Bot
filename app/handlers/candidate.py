"""Контур кандидата: визард профиля, лента вакансий за неделю, лайки/репорты."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import datetime, timezone

from aiogram import Bot, F, Router, html
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Document, Message

from app import geo, repo, texts
from app.distribution import (
    Ctx, deliver_digest_page, send_candidate_card, send_vacancy_card,
    vacancy_like_state,
)
from app.handlers.filters import TEXT, TEXT_OR_SKIP
from app.keyboards import (
    REPORT_REASONS, apply_confirm_kb, application_decision_kb,
    cand_extra_offer_kb, cand_extra_step_kb, country_kb, digest_more_kb,
    pager_kb, report_action_kb, report_reasons_kb, role_choice_kb, roles_kb,
    subs_kb, vacancy_full_kb,
)
from app.keyboards import _kb, cb, cb as cbb  # cbb — внутри хендлеров с параметром cb

from app.models import SavedSearch, utcnow

log = logging.getLogger("otw.candidate")

router = Router(name="candidate")

CV_EXTENSIONS = (".pdf", ".doc", ".docx", ".rtf", ".txt", ".odt")
# C2: минимум «О себе» — настройка CAND_ABOUT_MIN в конфиге (по умолчанию 60)
# v1.8 T9: потолок размера CV — из конфига (CV_MAX_MB, по умолчанию 5 МБ);
# раньше был захардкожен 15 МБ и раздувал BLOB'и в БД и бэкапы Railway


class CandW(StatesGroup):
    consent = State()  # T5: согласие на обработку данных — первый шаг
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


class Find(StatesGroup):
    """v1.7 T8: явный поиск вакансий по словам (/find). Состояние НЕ
    сбрасывается после первой страницы — можно сразу вводить новый запрос."""

    query = State()


# ---------------------------------------------------------------- визард


# ---------------------------------------------------------------- согласие (T5)


@router.callback_query(CandW.consent, F.data == "cand_consent:yes")
async def w_consent_yes(cb: CallbackQuery, state: FSMContext):
    """Согласие дано: фиксируем момент в FSM — он попадёт в профиль при
    сохранении (consent_at).

    v2.2 T5: быстрый старт «сначала ценность» — имя берём из Telegram
    (first_name, до 120 символов), шаг CandW.name пропускается; сразу
    выбор ролей (Шаг 1/3). Анкета для рекрутеров (должность, о себе, CV,
    фото, страна) заполняется позже, по желанию — на подбор вакансий она
    не влияет."""
    await cb.answer()
    name = (cb.from_user.first_name or "").strip()[:120]
    await state.update_data(consent_at=utcnow().isoformat(), name=name)
    await state.set_state(CandW.roles)
    await state.update_data(sel_roles=[], sel_levels=[], page=0)
    await cb.message.answer(texts.CAND_ROLES, reply_markup=roles_kb(0, set()))


@router.callback_query(CandW.consent, F.data == "cand_consent:no")
async def w_consent_no(cb: CallbackQuery, state: FSMContext):
    """Без согласия анкеты не будет: FSM очищается, профиль не создаётся."""
    await cb.answer()
    await state.clear()
    await cb.message.answer(texts.CONSENT_DECLINED)


@router.callback_query(CandW.consent)
async def w_consent_other(cb: CallbackQuery):
    """Лишние колбэки на экране согласия (перезалипшая клавиатура)."""
    await cb.answer()


@router.message(CandW.name, TEXT)
async def w_name(m: Message, state: FSMContext):
    await state.update_data(name=m.text.strip()[:120])
    await state.set_state(CandW.title)
    await m.answer(texts.CAND_TITLE)


@router.callback_query(CandW.name, F.data == "cand_name:tg")
async def w_name_tg(cb: CallbackQuery, state: FSMContext):
    """C2: кнопка «Я — <имя из Telegram>» — берём имя из профиля и идём
    сразу к шагу должности."""
    name = (cb.from_user.first_name or "").strip()[:120]
    if not name:
        await cb.answer("В профиле Telegram нет имени — введите своё",
                        show_alert=True)
        return
    await cb.answer()
    await state.update_data(name=name)
    await state.set_state(CandW.title)
    await cb.message.answer(texts.CAND_TITLE)


@router.message(CandW.name)
async def w_name_invalid(m: Message):
    """Неподходящий тип (фото/файл) — подсказка, а не тишина (P0-2)."""
    await m.answer(texts.NEED_TEXT)


@router.message(CandW.title, TEXT_OR_SKIP)
async def w_title(m: Message, state: FSMContext):
    """Должность — шаг 1/6 дополнения анкеты (v2.2 T5).

    Необязательный: /skip и кнопка «Пропустить» оставляют поле пустым —
    оно не затирает существующее значение при сохранении."""
    text = (m.text or "").strip()
    await state.update_data(title="" if text.startswith("/skip")
                            else text[:120])
    await state.set_state(CandW.about)
    await m.answer(texts.CAND_ABOUT,
                   reply_markup=cand_extra_step_kb("skip:cand_about"))


@router.callback_query(CandW.title, F.data == "skip:cand_title")
async def skip_title(cb: CallbackQuery, state: FSMContext):
    """v2.2 T5: кнопка «Пропустить» на шаге должности."""
    await cb.answer()
    await state.update_data(title="")
    await state.set_state(CandW.about)
    await cb.message.answer(
        texts.CAND_ABOUT, reply_markup=cand_extra_step_kb("skip:cand_about"))


@router.message(CandW.title)
async def w_title_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(CandW.about, TEXT_OR_SKIP)
async def w_about(m: Message, state: FSMContext, ctx: Ctx):
    """C2: минимум «О себе» — настройка CAND_ABOUT_MIN (60 символов).

    v2.2 T5: шаг необязательный — /skip и кнопка «Пропустить» работают
    (текст короче минимума по-прежнему не принимается)."""
    text = (m.text or "").strip()
    if not text.startswith("/skip"):
        min_chars = ctx.cfg.cand_about_min
        if len(text) < min_chars:
            await m.answer(
                f"Слишком коротко: {len(text)} символов из {min_chars}. "
                "Расскажите чуть подробнее — опыт, стек, чего хотите.")
            return
        await state.update_data(about=text[:4000])
    else:
        await state.update_data(about="")
    await state.set_state(CandW.cv)
    # v2.2 T5: шаг 3/6 дополнения анкеты; быстрый путь «Пропустить CV,
    # ссылки и фото» ведёт сразу к стране (последний шаг)
    await m.answer(texts.CAND_CV,
                   reply_markup=cand_extra_step_kb(
                       "skip:cand_cv", second_skip="skip:cand_optional"))


@router.callback_query(CandW.about, F.data == "skip:cand_about")
async def skip_about(cb: CallbackQuery, state: FSMContext):
    """v2.2 T5: кнопка «Пропустить» на шаге «О себе»."""
    await cb.answer()
    await state.update_data(about="")
    await state.set_state(CandW.cv)
    await cb.message.answer(
        texts.CAND_CV,
        reply_markup=cand_extra_step_kb(
            "skip:cand_cv", second_skip="skip:cand_optional"))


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


@router.message(CandW.cv, F.document)
async def w_cv(m: Message, state: FSMContext, ctx: Ctx):
    """CV: только документ допустимого формата (B2.3), не больше CV_MAX_MB
    (по умолчанию 5 МБ, v1.8 T9 — настраивается).

    В FSM храним только file_id — байты скачаем один раз при сохранении
    профиля (A8: никаких временных файлов на диске)."""
    doc: Document = m.document
    # v1.8 T9: лимит из конфига; фактическое число — в тексте ошибки
    max_bytes = ctx.cfg.cv_max_mb * 1024 * 1024
    if (doc.file_size or 0) > max_bytes:
        await m.answer(texts.CAND_CV_TOO_BIG.format(mb=ctx.cfg.cv_max_mb))
        return
    name = (doc.file_name or "").lower()
    if not any(name.endswith(ext) for ext in CV_EXTENSIONS):
        await m.answer(texts.CAND_CV_BAD_FORMAT)
        return
    await state.update_data(
        cv_file_id=doc.file_id,
        cv_file_name=(doc.file_name or "cv.pdf")[:250])
    await state.set_state(CandW.links)
    # v1.9 T1: текст обещает «Можно пропустить кнопкой ниже» — кнопка
    # действительно показывается (раньше уходил только текст);
    # v2.2 T5: + «Завершить позже» (шаг 4/6 дополнения анкеты)
    await m.answer(texts.CAND_LINKS,
                   reply_markup=cand_extra_step_kb("skip:cand_links"))


@router.message(CandW.cv, TEXT_OR_SKIP)
async def w_cv_skip_msg(m: Message, state: FSMContext):
    """CV необязателен (B2.2): /skip пропускает шаг."""
    await state.update_data(cv_file_id="", cv_file_name="")
    await state.set_state(CandW.links)
    await m.answer(texts.CAND_LINKS,
                   reply_markup=cand_extra_step_kb("skip:cand_links"))


@router.callback_query(CandW.cv, F.data == "skip:cand_cv")
async def skip_cv(cb: CallbackQuery, state: FSMContext):
    """Кнопка «Пропустить» на шаге CV."""
    await cb.answer()
    await state.update_data(cv_file_id="", cv_file_name="")
    await state.set_state(CandW.links)
    await cb.message.answer(texts.CAND_LINKS,
                            reply_markup=cand_extra_step_kb("skip:cand_links"))


@router.callback_query(CandW.cv, F.data == "skip:cand_optional")
async def skip_optional(cb: CallbackQuery, state: FSMContext):
    """v1.9 T6 + v2.2 T5: быстрый путь — пропустить CV, ссылки и фото разом.

    Кто не хочет возиться с файлами, попадает сразу к последнему шагу
    анкеты (страна); поля остаются пустыми (CV сброшен явно, links/foto
    и так пусты) — при сохранении пустые значения существующие данные
    не затирают."""
    await cb.answer()
    await state.update_data(cv_file_id="", cv_file_name="")
    await _after_photo_cb(cb, state)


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
    await m.answer(texts.CAND_PHOTO,
                   reply_markup=cand_extra_step_kb("skip:cand_photo"))


async def _go_photo_cb(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CandW.photo)
    await cb.message.answer(
        texts.CAND_PHOTO, reply_markup=cand_extra_step_kb("skip:cand_photo"))


@router.message(CandW.photo, F.photo)
async def w_photo(m: Message, state: FSMContext):
    """Фото: в FSM только file_id, байты — при сохранении профиля (A8)."""
    await state.update_data(photo_file_id=m.photo[-1].file_id)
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
    """Фото/видео пройдены — последний шаг анкеты: страна (v2.2 T5).

    v2.2 T7: выбор страны — клавиатура топ-8 + «Другая» (ввод текстом)
    + «Пропустить»/«Завершить позже». Роли и уровни выбираются раньше,
    в быстром старте (Шаг 1/3 и 2/3)."""
    await state.set_state(CandW.country)
    await m.answer(texts.CAND_COUNTRY, reply_markup=country_kb())


async def _after_photo_cb(cb: CallbackQuery, state: FSMContext):
    await state.set_state(CandW.country)
    await cb.message.answer(texts.CAND_COUNTRY, reply_markup=country_kb())


@router.message(CandW.country, TEXT_OR_SKIP)
async def w_country(m: Message, state: FSMContext, ctx: Ctx, session):
    """Страна — последний шаг (6/6) дополнения анкеты (v2.2 T5).

    Текст (кнопка «Другая страна»): свободный ввод; ISO-код считается
    при сохранении. Анкета сохраняется здесь: заполненные поля
    дописываются в профиль, пустые — не затирают существующие;
    роли/уровни/периодичность не трогаем. После — итоговая карточка."""
    text = (m.text or "").strip()
    await state.update_data(country="" if text.startswith("/skip")
                            else text[:60])
    await _finish_cand_extra(m, state, ctx, session)


@router.callback_query(CandW.country, F.data.startswith("cgeo:"))
async def w_country_pick(cb: CallbackQuery, state: FSMContext, ctx: Ctx,
                          session):
    """v2.2 T7: страна кнопкой из топ-8 — сразу финал анкеты;
    «Другая» (cgeo:other) — ввод текстом (как раньше)."""
    code = cb.data.split(":", 1)[1]
    if code == "other":
        await cb.answer()
        await cb.message.answer(
            "Напишите вашу страну одним сообщением "
            "(например: <i>Польша</i> или <i>удалённо — не важно</i>)")
        return
    from app.keyboards import GEO_COUNTRY_NAMES
    name = GEO_COUNTRY_NAMES.get(code)
    if name is None:
        await cb.answer()
        return
    await cb.answer()
    await state.update_data(country=name)
    await _finish_cand_extra(cb.message, state, ctx, session)


@router.callback_query(CandW.country, F.data == "skip:cand_country")
async def skip_country(cb: CallbackQuery, state: FSMContext, ctx: Ctx,
                        session):
    """v2.2 T5: кнопка «Пропустить» на шаге страны — сохранить как есть."""
    await cb.answer()
    await state.update_data(country="")
    await _finish_cand_extra(cb.message, state, ctx, session)


@router.message(CandW.country)
async def w_country_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def save_candidate_from_state(ctx: Ctx, session, user, data: dict,
                                    frequency: str):
    """Собрать профиль кандидата из FSM-данных визарда (вызывается на fq:*).

    A8: байты фото/CV скачиваются здесь — один раз, непосредственно перед
    записью в БД (в FSM хранятся только file_id). Скачивание упало —
    сохраняем профиль с file_id и пустым блобом: карточка всё равно уйдёт
    по file_id, а пользователю ошибку не показываем.

    v1.7 T7: байты CV сверяются с сигнатурой заявленного формата
    (app/files.py): подменённый файл (exe под именем cv.pdf) не
    сохраняется вовсе — ни блоб, ни file_id; пользователю уходит
    CAND_CV_REJECTED (ошибки отправки глотаем — сохранение важнее).

    v1.8 T9: повторная проверка размера по фактическим байтам —
    file_size в сообщении может отсутствовать/врать, а блоб едет в БД
    (по умолчанию потолок 5 МБ, CV_MAX_MB).
    """
    from app.files import cv_bytes_match

    photo_file_id = data.get("photo_file_id", "")
    cv_file_id = data.get("cv_file_id", "")
    photo_blob = await _download(ctx.bot, photo_file_id) if photo_file_id else None
    cv_blob = await _download(ctx.bot, cv_file_id) if cv_file_id else None
    cv_file_name = data.get("cv_file_name", "")

    async def _reject_cv(text: str) -> None:
        """Сбросить CV (блоб, file_id, имя) и уведомить пользователя;
        ошибки отправки глотаем — сохранение профиля важнее."""
        try:
            await ctx.bot.send_message(user.id, text)
        except Exception as e:  # noqa: BLE001 — чат мог закрыться
            log.debug("уведомление о CV не дошло: %s", e)

    # v1.8 T9: сначала потолок размера по факту (блоб едет в БД)
    if cv_blob is not None and len(cv_blob) > ctx.cfg.cv_max_mb * 1024 * 1024:
        log.warning("CV больше %d МБ (%d байт) — не сохраняю",
                    ctx.cfg.cv_max_mb, len(cv_blob))
        cv_blob = None
        cv_file_id = ""
        cv_file_name = ""
        await _reject_cv(texts.CAND_CV_TOO_BIG.format(mb=ctx.cfg.cv_max_mb))
    elif cv_blob is not None and not cv_bytes_match(cv_file_name, cv_blob):
        log.warning("CV не похож на %s (сигнатура не совпала) — не сохраняю",
                    cv_file_name or "заявленный формат")
        cv_blob = None
        cv_file_id = ""
        cv_file_name = ""
        await _reject_cv(
            texts.CAND_CV_REJECTED.format(mb=ctx.cfg.cv_max_mb))
    # T5: согласие фиксировалось в FSM на первом шаге визарда; распарсь ISO
    raw_consent = data.get("consent_at") or ""
    try:
        consent_at = datetime.fromisoformat(raw_consent) if raw_consent else None
    except ValueError:
        consent_at = None
    country = data.get("country", "")
    cand = await repo.set_candidate(
        session, user.id,
        display_name=data.get("name", ""),
        title=data.get("title", ""),
        about=data.get("about", ""),
        country=country,
        country_code=geo.country_code(country),  # v2.2 T7: код страны анкеты
        links=data.get("links", ""),
        contact=f"@{user.username}" if user.username else "",
        photo_blob=photo_blob,
        photo_file_id=photo_file_id,
        video_file_id=data.get("video_file_id", ""),
        cv_blob=cv_blob,
        cv_file_id=cv_file_id,
        cv_file_name=cv_file_name,
        roles=data.get("sel_roles", []),
        levels=data.get("sel_levels", []),
        frequency=frequency,
        consent_at=consent_at,
    )
    return cand


# ---------------------------------------------------------------- дополнение анкеты (v2.2 T5)


_EXTRA_STATES = frozenset(s.state for s in (
    CandW.title, CandW.about, CandW.cv, CandW.links, CandW.photo,
    CandW.country))


async def _save_cand_extra(ctx: Ctx, session, user, data: dict) -> None:
    """Сохранить дополненные поля анкеты в существующий профиль.

    В repo.set_candidate уходят ТОЛЬКО заполненные поля (пустые значения
    там не затирают данные); roles/levels/frequency и уже существующие
    файлы не передаём вовсе. Байты CV/фото скачиваются здесь, один раз,
    с проверкой размера и сигнатуры — как в save_candidate_from_state."""
    from app.files import cv_bytes_match

    fields: dict = {}
    for key, limit in (("title", 120), ("about", 4000),
                       ("links", 500), ("country", 60)):
        value = (data.get(key) or "").strip()
        if value:
            fields[key] = value[:limit]
            # v2.2 T7: страна пишется вместе с ISO-кодом (гео-фильтр)
            if key == "country":
                fields["country_code"] = geo.country_code(value)

    cv_file_id = data.get("cv_file_id", "")
    if cv_file_id:
        cv_file_name = data.get("cv_file_name", "")
        blob = await _download(ctx.bot, cv_file_id)
        if blob is not None and len(blob) > ctx.cfg.cv_max_mb * 1024 * 1024:
            log.warning("CV больше %d МБ — не сохраняю", ctx.cfg.cv_max_mb)
            try:
                await ctx.bot.send_message(
                    user.id, texts.CAND_CV_TOO_BIG.format(mb=ctx.cfg.cv_max_mb))
            except Exception as e:  # noqa: BLE001 — сохранение важнее
                log.debug("уведомление о CV не дошло: %s", e)
        elif blob is not None and not cv_bytes_match(cv_file_name, blob):
            log.warning("CV не похож на заявленный формат — не сохраняю")
            try:
                await ctx.bot.send_message(
                    user.id,
                    texts.CAND_CV_REJECTED.format(mb=ctx.cfg.cv_max_mb))
            except Exception as e:  # noqa: BLE001
                log.debug("уведомление о CV не дошло: %s", e)
        else:
            fields["cv_blob"] = blob
            fields["cv_file_id"] = cv_file_id
            fields["cv_file_name"] = cv_file_name

    photo_file_id = data.get("photo_file_id", "")
    if photo_file_id:
        fields["photo_blob"] = await _download(ctx.bot, photo_file_id)
        fields["photo_file_id"] = photo_file_id
    if data.get("video_file_id"):
        fields["video_file_id"] = data["video_file_id"]

    await repo.set_candidate(session, user.id, **fields)


async def _finish_cand_extra(m: Message, state: FSMContext, ctx: Ctx,
                             session) -> None:
    """Финал дополнения анкеты: сохранить заполненное и показать карточку."""
    data = await state.get_data()
    await _save_cand_extra(ctx, session, m.from_user, data)
    await state.clear()
    await m.answer(texts.CAND_EXTRA_DONE)
    cand = await repo.get_candidate(session, m.from_user.id)
    if cand:
        await send_candidate_card(ctx.bot, session, m.from_user.id, cand,
                                  m.from_user.id, self_view=True)


@router.callback_query(F.data == "cand_extra:start")
async def cand_extra_start(cb: CallbackQuery, state: FSMContext, session):
    """v2.2 T5: дополнение анкеты — с кнопки-предложения после первой
    подборки или с экрана профиля (пока анкета пустая).

    Шаги: должность → о себе → CV → ссылки → фото/видео → страна;
    каждый можно пропустить или «Завершить позже»."""
    await cb.answer()
    cand = await repo.get_candidate(session, cb.from_user.id)
    if cand is None:
        await cb.message.answer(
            "Сначала пройдите быстрый старт: /start → «Кандидат».")
        return
    await state.set_state(CandW.title)
    # накопленные в прошлый раз незавершённые поля не тащим
    await state.update_data(title="", about="", country="", links="",
                            cv_file_id="", cv_file_name="",
                            photo_file_id="", video_file_id="")
    await cb.message.answer(texts.CAND_TITLE,
                            reply_markup=cand_extra_step_kb("skip:cand_title"))


@router.callback_query(F.data == "cand_extra:later")
async def cand_extra_later(cb: CallbackQuery, state: FSMContext, ctx: Ctx,
                           session):
    """v2.2 T5: «Позже» (на предложении) / «Завершить позже» (на шаге).

    Посреди анкеты введённое на пройденных шагах сохраняется — труд не
    теряется; на экране предложения — просто откладываем на потом."""
    await cb.answer()
    current = await state.get_state()
    if current in _EXTRA_STATES:
        data = await state.get_data()
        await _save_cand_extra(ctx, session, cb.from_user, data)
        await state.clear()
        await cb.message.answer(texts.CAND_EXTRA_LATER)
        return
    await cb.message.answer(
        "Хорошо — анкету можно заполнить в любой момент: "
        "/profile → «📝 Заполнить анкету».")


async def offer_candidate_extra(m: Message, ctx: Ctx, session,
                                user_id: int) -> None:
    """v2.2 T5: первые вакансии + предложение дополнить анкету."""
    await show_vacancies(m, ctx, session, user_id,
                         empty_text=texts.FIRST_MATCH_EMPTY)
    await m.answer(texts.CAND_EXTRA_OFFER,
                   reply_markup=cand_extra_offer_kb())


async def maybe_offer_candidate_extra(m: Message, ctx: Ctx, session,
                                      user_id: int) -> None:
    """Предложение дополнить анкету — только пока она пустая (нет
    должности и «о себе»); заполненную не навязываем."""
    cand = await repo.get_candidate(session, user_id)
    if not cand:
        return
    if (cand.title or "").strip() and (cand.about or "").strip():
        return
    await offer_candidate_extra(m, ctx, session, user_id)


# ---------------------------------------------------------------- лента вакансий


async def show_vacancies(m: Message, ctx: Ctx, session, user_id: int,
                         offset: int = 0, empty_text: str | None = None,
                         anchor: int | None = None):
    """Лента «Вакансии за неделю» (v1.7 T5: страницы по стабильному срезу).

    anchor — unix-секунды UTC, фиксирующие выдачу: все страницы кнопки
    «Ещё ›» листают один и тот же срез (approved_at <= anchor), поэтому
    вакансия, одобренная между страницами, не повторяет последнюю карточку
    предыдущей страницы и не сдвигает total. None = «сейчас» (первая
    страница/старые кнопки vac:<offset>)."""
    cand = await repo.get_candidate(session, user_id)
    if not cand:
        await m.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())
        return
    if anchor is None:
        anchor = int(time.time())
    # наивный UTC — единый паттерн времени проекта (models.utcnow)
    until = datetime.fromtimestamp(anchor, tz=timezone.utc).replace(tzinfo=None)
    vacs, total = await repo.week_vacancies(
        session, cand, limit=ctx.cfg.browse_page_size, offset=offset,
        until=until)
    if not vacs and offset == 0:
        # v2.5: CTA из пустого экрана — расширить фильтры (все вакансии,
        # форматы) — вместо тупика
        await m.answer(
            empty_text or texts.NO_VACANCIES,
            reply_markup=_kb([[cb("⚙️ Настройки", "settings:open")]]))
        return
    # v2.2 T10: заголовок первой страницы — новичку видно, что за карточки
    if offset == 0:
        await m.answer(texts.FEED_HEADER.format(total=total))
    seen = await repo.sent_ids(session, user_id, [v.id for v in vacs])
    for v in vacs:
        await send_vacancy_card(ctx.bot, session, user_id, v, user_id)
        if v.id not in seen:
            await repo.add_sent(session, user_id, v.id, "browse")
        await asyncio.sleep(ctx.cfg.send_delay)
    if offset + ctx.cfg.browse_page_size < total:
        await m.answer(
            f"Вакансий по вашему профилю за неделю: {total}",
            reply_markup=pager_kb("vac", offset, ctx.cfg.browse_page_size,
                                  total, suffix=f":{anchor}"))
    elif offset:
        await m.answer("Это все вакансии за неделю по вашему профилю.")


@router.message(Command("vacancies"))
async def cmd_vacancies(m: Message, ctx: Ctx, session):
    await show_vacancies(m, ctx, session, m.from_user.id)


@router.callback_query(F.data.startswith("vac:"))
async def vac_page(cb: CallbackQuery, ctx: Ctx, session):
    """Пагинация ленты. v1.7 T5: формат vac:<offset>:<anchor> — срез
    выдачи; старые кнопки vac:<offset> и меню vac:0 работают как раньше
    (anchor = сейчас). Невалидные числа — тихий cb.answer без исключения."""
    parts = cb.data.split(":")
    try:
        offset = int(parts[1])
    except (IndexError, ValueError):
        await cb.answer()
        return
    anchor: int | None = None
    if len(parts) > 2:
        try:
            anchor = int(parts[2])
        except ValueError:
            await cb.answer()
            return
    await cb.answer()
    await show_vacancies(cb.message, ctx, session, cb.from_user.id, offset,
                         anchor=anchor)


# ---------------------------------------------------------------- подписки на запросы (v2.2 T8)


async def _show_subs(m: Message, ctx: Ctx, session, user_id: int) -> None:
    """Экран «🔔 Мои подписки»: список запросов с кнопкой удаления."""
    subs = await repo.list_saved_searches(session, user_id)
    if not subs:
        await m.answer(texts.SS_EMPTY,
                       reply_markup=_kb([[cb("🔍 Поиск вакансий", "find:start")]]))
        return
    await m.answer(
        texts.SS_LIST_TITLE,
        reply_markup=subs_kb([(ss.id, ss.query) for ss in subs]))


@router.message(Command("subs"))
async def cmd_subs(m: Message, ctx: Ctx, session):
    """/subs — подписки на поисковые запросы (добавляются из /find)."""
    await _show_subs(m, ctx, session, m.from_user.id)


@router.callback_query(F.data == "ss:list")
async def ss_list(cb: CallbackQuery, ctx: Ctx, session):
    await cb.answer()
    await _show_subs(cb.message, ctx, session, cb.from_user.id)


@router.callback_query(F.data.startswith("ss:add:"))
async def ss_add(cb: CallbackQuery, state: FSMContext, ctx: Ctx, session):
    """«Следить за запросом»: хеш — в callback_data, запрос — в FSM-данных
    Find (лимит 64 байта). Лимит подписок и дубликаты — алертами."""
    hsh = cb.data.split(":", 2)[2]
    data = await state.get_data()
    query = (data.get("ss_map") or {}).get(hsh, "")
    if not query:
        await cb.answer("Запрос устарел — введите заново: /find",
                        show_alert=True)
        return
    res = await repo.add_saved_search(
        session, cb.from_user.id, query, ctx.cfg.saved_search_max)
    if res == "limit":
        await cb.answer(
            f"Максимум {ctx.cfg.saved_search_max} подписок", show_alert=True)
        return
    if res == "dup":
        await cb.answer("Уже отслеживаете", show_alert=True)
        return
    await cb.answer("🔔 Подписка сохранена")
    await cb.message.answer(texts.SS_ADDED.format(query=query))


@router.callback_query(F.data.startswith("ss:del:"))
async def ss_del(cb: CallbackQuery, ctx: Ctx, session):
    """Удалить подписку (только свою) и перерисовать список."""
    try:
        sid = int(cb.data.split(":", 2)[2])
    except ValueError:
        await cb.answer()
        return
    sub = await session.get(SavedSearch, sid)
    if sub is None or sub.user_id != cb.from_user.id:
        await cb.answer()
        return
    query = sub.query
    ok = await repo.delete_saved_search(session, cb.from_user.id, sid)
    if not ok:
        await cb.answer()
        return
    await cb.answer()
    subs = await repo.list_saved_searches(session, cb.from_user.id)
    await cb.message.answer(texts.SS_DELETED.format(query=query))
    if subs:
        await cb.message.answer(
            texts.SS_LIST_TITLE,
            reply_markup=subs_kb([(ss.id, ss.query) for ss in subs]))
    else:
        await cb.message.answer(
            texts.SS_EMPTY,
            reply_markup=_kb([[cbb("🔍 Поиск вакансий", "find:start")]]))


@router.callback_query(F.data == "ss:noop")
async def ss_noop(cb: CallbackQuery):
    """Кнопка-ярлык с текстом запроса — ничего не делает."""
    await cb.answer()


# ---------------------------------------------------------------- поиск вакансий (/find, v1.7 T8)


def _find_words(raw: str) -> list[str]:
    """Слова запроса: lower, длина ≥ 2, максимум 5 (как в поиске анкет)."""
    return [w for w in (raw or "").lower().split() if len(w) >= 2][:5]


def _ss_hash(words: list[str]) -> str:
    """v2.2 T8: короткий хеш нормализованного запроса для callback_data
    (лимит 64 байта); сам запрос лежит в FSM-данных Find."""
    return hashlib.sha1(" ".join(words).encode()).hexdigest()[:10]


@router.message(Command("find"))
@router.callback_query(F.data == "find:start")
async def find_start(event, state: FSMContext, ctx: Ctx, session):
    """Явный поиск вакансий по словам: доступен кандидатам и админам.

    Профиля кандидата нет и пользователь не админ — подсказка пройти
    анкету (как у ленты): без анкеты поиск доступен только богу-режиму."""
    m = event.message if isinstance(event, CallbackQuery) else event
    if isinstance(event, CallbackQuery):
        await event.answer()
    cand = await repo.get_candidate(session, event.from_user.id)
    if cand is None and not ctx.cfg.is_admin(event.from_user.id):
        await m.answer(texts.ROLE_CHOICE, reply_markup=role_choice_kb())
        return
    await state.set_state(Find.query)
    await m.answer(texts.FIND_PROMPT)


@router.message(Find.query, TEXT)
async def find_run(m: Message, state: FSMContext, ctx: Ctx, session):
    """Запрос принят: слова нормализуются, исходная строка и anchor среза
    сохраняются в FSM, показывается первая страница. Состояние НЕ
    сбрасываем — можно сразу ввести другой запрос."""
    words = _find_words(m.text or "")
    if not words:
        await m.answer(texts.FIND_TOO_SHORT)
        return
    await state.update_data(find_q=(m.text or "")[:100],
                            anchor=int(time.time()))
    await _show_find_page(m, ctx, session, state, m.from_user.id, 0)


@router.message(Find.query)
async def find_query_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def _show_find_page(m: Message, ctx: Ctx, session, state: FSMContext,
                          user_id: int, offset: int = 0,
                          anchor: int | None = None):
    """Страница результатов /find: карточки + add_sent(..., "browse") для
    ещё не отправленных (как в ленте), пагинация со стабильным anchor
    (T5): страницы одного запроса листают один срез выдачи.

    v2.2 T8: под пагинацией кнопка «Следить за запросом» — хеш запроса
    в callback_data, сам нормализованный запрос — в FSM-данных Find
    (ss_map), чтобы уложиться в лимит 64 байта."""
    data = await state.get_data()
    raw = data.get("find_q", "")
    if not raw:
        await m.answer(texts.FIND_EXPIRED)
        return
    if anchor is None:
        anchor = data.get("anchor") or int(time.time())
    words = _find_words(raw)
    if not words:
        await m.answer(texts.FIND_TOO_SHORT)
        return
    # v2.2 T8: нормализованный запрос доступен для подписки
    ss_map = dict(data.get("ss_map") or {})
    ss_map[_ss_hash(words)] = " ".join(words)
    await state.update_data(ss_map=ss_map)
    # наивный UTC — единый паттерн времени проекта (models.utcnow)
    until = datetime.fromtimestamp(anchor, tz=timezone.utc).replace(tzinfo=None)
    vacs, total = await repo.search_vacancies(
        session, words, ttl_days=ctx.cfg.vacancy_ttl_days,
        limit=ctx.cfg.browse_page_size, offset=offset, until=until)
    if not vacs and offset == 0:
        await m.answer(
            texts.FIND_EMPTY,
            reply_markup=_kb([[cb("🔎 Вакансии за неделю", "vac:0")]]))
        return
    seen = await repo.sent_ids(session, user_id, [v.id for v in vacs])
    for v in vacs:
        await send_vacancy_card(ctx.bot, session, user_id, v, user_id)
        if v.id not in seen:
            await repo.add_sent(session, user_id, v.id, "browse")
        await asyncio.sleep(ctx.cfg.send_delay)
    follow = cb(texts.SS_FOLLOW_BTN, f"ss:add:{_ss_hash(words)}")
    if offset + ctx.cfg.browse_page_size < total:
        kb = pager_kb("fnd", offset, ctx.cfg.browse_page_size,
                      total, suffix=f":{anchor}")
        kb.inline_keyboard.append([follow])  # под пагинацией
        await m.answer(f"Найдено вакансий: {total}", reply_markup=kb)
    elif offset:
        await m.answer(
            f"Найдено вакансий: {total} — это всё. /find — новый поиск.",
            reply_markup=_kb([[follow]]))
    else:
        await m.answer(texts.SS_FOLLOW_ASK, reply_markup=_kb([[follow]]))


@router.callback_query(F.data.startswith("fnd:"))
async def fnd_page(cb: CallbackQuery, ctx: Ctx, session, state: FSMContext):
    """Пагинация /find: fnd:<offset>:<anchor>. Запрос берётся из FSM;
    его нет (сброшен /start или новым диалогом) — алерт «введите заново»."""
    parts = cb.data.split(":")
    try:
        offset = int(parts[1])
        anchor = int(parts[2])
    except (IndexError, ValueError):
        await cb.answer()
        return
    data = await state.get_data()
    if not data.get("find_q"):
        await cb.answer(texts.FIND_EXPIRED, show_alert=True)
        return
    await cb.answer()
    await _show_find_page(cb.message, ctx, session, state, cb.from_user.id,
                          offset, anchor=anchor)


# ---------------------------------------------------------------- понравившиеся вакансии (v1.7 T9)


@router.message(Command("liked"))
@router.callback_query(F.data.startswith("lkd:"))
async def liked_vacancies_page(event, ctx: Ctx, session):
    """«Понравившиеся вакансии»: лайкнутые ❤️, свежие по времени лайка.

    Карточки отправляются без записи в sent_vacancies (это личный
    список, а не подборка). Пагинация — обычный offset: лайкнуть новую
    вакансию между страницами здесь не страшно (список не сдвигается —
    сортировка по времени лайка, новая встаёт в начало)."""
    m = event.message if isinstance(event, CallbackQuery) else event
    offset = 0
    if isinstance(event, CallbackQuery):
        await event.answer()
        parts = (event.data or "").split(":")
        try:
            offset = int(parts[1])
        except (IndexError, ValueError):
            await event.answer()
            return
    vacs, total = await repo.liked_vacancies(
        session, event.from_user.id,
        limit=ctx.cfg.browse_page_size, offset=offset)
    if not vacs:
        await m.answer(
            texts.LIKED_EMPTY,
            reply_markup=_kb([[cb("🔎 Вакансии за неделю", "vac:0")]]))
        return
    # v2.5: заголовок списка — как у ленты недели, счётчик виден сразу
    if offset == 0:
        await m.answer(f"❤️ <b>Понравившиеся вакансии</b> — всего {total}")
    for v in vacs:
        await send_vacancy_card(ctx.bot, session, event.from_user.id, v,
                                event.from_user.id)
        await asyncio.sleep(ctx.cfg.send_delay)
    if offset + ctx.cfg.browse_page_size < total:
        await m.answer(
            f"Понравившихся вакансий: {total}",
            reply_markup=pager_kb("lkd", offset, ctx.cfg.browse_page_size,
                                  total))
    elif offset:
        await m.answer("Это все понравившиеся вакансии.")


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
            v.contact_url, v.contact_kind, v.id, count, liked,
            can_apply=bool(v.author_user_id)))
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
    # авто-скрытие: нерешённых жалоб от разных людей больше порога (0 — выкл);
    # жалобы автора самой вакансии не считаются (B7)
    threshold = ctx.cfg.report_autohide_threshold
    reporters = (await repo.unresolved_vacancy_reporters(
        session, vid, ignore_user=v.author_user_id) if threshold > 0 else 0)
    if threshold > 0 and reporters >= threshold:
        v.status = "hidden"  # B7: не rejected — модератор может вернуть
        v.rejection_note = "авто: жалобы"
        await _alert_autohidden(ctx, vid, reporters, threshold)
        # рекрутеру-автору — уведомление (не критично, если не дошло)
        if v.author_user_id:
            try:
                await ctx.bot.send_message(
                    v.author_user_id,
                    texts.NOTIFY_VAC_AUTOHIDDEN.format(
                        title=html.quote((v.title or "")[:80])),
                    parse_mode="HTML")
            except Exception as e:  # noqa: BLE001
                log.debug("Уведомление о скрытии не дошлось автору: %s", e)
    likes, liked = await vacancy_like_state(session, vid, cb.from_user.id)
    try:
        await cb.message.edit_reply_markup(reply_markup=vacancy_full_kb(
            v.contact_url, v.contact_kind, v.id, likes, liked,
            can_apply=bool(v.author_user_id)))
    except Exception:  # noqa: BLE001
        pass
    await cb.answer(texts.REPORT_THANKS, show_alert=False)
    # алерт админу в предложку: id репорта + кнопки «скрыть/отклонить»
    try:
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
    """«Вакансия скрыта автоматически» — админу в предложку с кнопками
    «вернуть в публикацию»/«оставить скрытой» (B7)."""
    from app.keyboards import autohide_kb

    try:
        await ctx.admin_bot.send_message(
            ctx.cfg.admin_chat_id,
            texts.ALERT_AUTOHIDDEN.format(vid=vacancy_id, n=reporters,
                                          threshold=threshold),
            parse_mode="HTML",
            reply_markup=autohide_kb(vacancy_id))
    except Exception as e:  # noqa: BLE001
        log.warning("Алерт об авто-скрытии не ушёл: %s", e)


# ---------------------------------------------------------------- отклики (v1.4)


async def _apply_checks(cb: CallbackQuery, ctx: Ctx, session, vid: int):
    """Семь проверок перед откликом (и на confirm, и на apply_ok —
    состояние могло измениться). None = отказ (ответ уже отправлен),
    иначе (vacancy, cand, author_user)."""
    # 1) вакансия есть, одобрена и принадлежит рекрутеру
    v = await repo.get_vacancy(session, vid)
    if v is None or v.status != "approved" or v.author_user_id is None:
        await cb.answer(texts.VACANCY_UNAVAILABLE, show_alert=True)
        return None
    # 2) не своя вакансия
    if v.author_user_id == cb.from_user.id:
        await cb.answer(texts.VAC_APPLY_OWN, show_alert=True)
        return None
    # 3) профиль кандидата существует
    cand = await repo.get_candidate(session, cb.from_user.id)
    if cand is None:
        await cb.answer(texts.VAC_APPLY_NEED_PROFILE, show_alert=True)
        return None
    # 4) анкета видима рекрутерам
    if not cand.searchable:
        await cb.answer(texts.VAC_APPLY_HIDDEN, show_alert=True)
        return None
    # 5) автор доступен: админ или активный рекрутер, не banned/blocked
    author = await repo.get_user(session, v.author_user_id)
    rec = await repo.get_recruiter(session, v.author_user_id)
    author_ok = (ctx.cfg.is_admin(v.author_user_id)
                 or (rec is not None and rec.active))
    if (author is None or author.banned or author.blocked
            or not author_ok):
        await cb.answer(texts.VAC_APPLY_RECRUITER_UNAVAILABLE, show_alert=True)
        return None
    # 6) ещё не откликался
    if await repo.has_applied(session, cb.from_user.id, vid):
        await cb.answer(texts.VAC_APPLY_DUP, show_alert=True)
        return None
    # 7) дневной лимит (админ без лимита)
    if not ctx.cfg.is_admin(cb.from_user.id):
        today = await repo.applications_today(session, cb.from_user.id)
        if today >= ctx.cfg.apply_max_per_day:
            await cb.answer(texts.VAC_APPLY_LIMIT, show_alert=True)
            return None
    return v, cand, author


@router.callback_query(F.data.startswith("apply:"))
async def apply_to_vacancy(cb: CallbackQuery, ctx: Ctx, session):
    """«📨 Откликнуться»: проверки → подтверждение с кнопками."""
    vid = int(cb.data.split(":")[1])
    checked = await _apply_checks(cb, ctx, session, vid)
    if checked is None:
        return
    v, _cand, _author = checked
    await cb.answer()
    await cb.message.answer(
        texts.VAC_APPLY_CONFIRM.format(
            title=html.quote((v.title or "")[:80])),
        reply_markup=apply_confirm_kb(v.id))


@router.callback_query(F.data == "apply_no")
async def apply_cancelled(cb: CallbackQuery):
    """Отмена отклика: убрать сообщение подтверждения."""
    await cb.answer()
    try:
        await cb.message.delete()
    except Exception:  # noqa: BLE001 — сообщение могли удалить руками
        pass


@router.callback_query(F.data.startswith("apply_ok:"))
async def apply_confirmed(cb: CallbackQuery, ctx: Ctx, session):
    """Отправка отклика: рекрутеру — уведомление + карточка кандидата,
    отклик фиксируется, CV/видео для него бесплатны до конца дня."""
    vid = int(cb.data.split(":")[1])
    checked = await _apply_checks(cb, ctx, session, vid)
    if checked is None:
        return
    v, cand, author = checked
    uid = cb.from_user.id
    title_q = html.quote((v.title or "")[:80])
    try:
        await ctx.bot.send_message(
            author.id, texts.VAC_APPLY_NOTIFY.format(title=title_q),
            parse_mode="HTML",
            # v1.8 T6: решение прямо из уведомления — пригласить/отказать
            reply_markup=application_decision_kb(v.id, uid))
        await send_candidate_card(ctx.bot, session, author.id, cand,
                                  viewer_id=author.id)
    except TelegramForbiddenError:
        # рекрутер закрыл чат с ботом — отклик НЕ сохраняем, кандидату отказ
        await repo.mark_blocked(session, author.id)
        log.info("Отклик на вакансию %s: рекрутер %s недоступен (Forbidden)",
                 vid, author.id)
        await cb.answer(texts.VAC_APPLY_RECRUITER_UNAVAILABLE, show_alert=True)
        return
    # остальные исключения не глотаем — их встретит errors_handler,
    # а транзакция откатится (отклик не повиснет «отправлен, но не записан»)
    await repo.add_application(session, uid, vid)
    # CV и видео в присланной карточке бесплатны для этого рекрутера сегодня
    await repo.mark_media_paid(session, "cv", author.id, uid)
    await repo.mark_media_paid(session, "vid", author.id, uid)
    log.info("Отклик: кандидат %s → вакансия %s (рекрутер %s)",
             uid, vid, author.id)
    await cb.answer(texts.VAC_APPLY_SENT)
    try:
        await cb.message.delete()
    except Exception:  # noqa: BLE001 — сообщение могли удалить руками
        pass
