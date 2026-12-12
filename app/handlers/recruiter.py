"""Контур рекрутера: профиль, публикация вакансии, поиск кандидатов, избранное."""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import timedelta

from aiogram import F, Router, html
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from app import repo, texts
from app.cards import vacancy_card_html
from app.distribution import Ctx, send_candidate_card, send_cv
from app.handlers.filters import TEXT, TEXT_OR_SKIP
from app.keyboards import (
    REPORT_REASONS, application_decision_kb, format_kb, pager_kb, recmod_kb,
    report_action_kb, report_reasons_kb, search_filters_kb, skip_kb,
    vac_level_kb, vac_mode_kb, vac_preview_kb,
)
from app.keyboards import _kb, cb as cbb, url as urlb
from app.models import utcnow
from app.parsing import TGContact, normalize_tg_contact
from app.roles import ROLES_BY_SLUG
from app.scam import SCAM_BLOCK_SCORE, scam_check
from app.textparse import parse_vacancy_text

log = logging.getLogger("otw.recruiter")

router = Router(name="recruiter")


class RecW(StatesGroup):
    name = State()
    company = State()
    about = State()
    contact = State()


class VacW(StatesGroup):
    mode = State()      # C1: текст целиком или по шагам
    title = State()
    company = State()
    salary = State()
    location = State()
    format = State()
    level = State()
    desc = State()
    contact = State()
    confirm = State()
    paste = State()     # C1: ожидаем текст вакансии целиком
    qtitle = State()    # C1: поправить заголовок превью
    qcontact = State()  # C1: в тексте не нашёлся контакт
    preview = State()   # C1: превью с кнопками отправки/правки/отмены


class Search(StatesGroup):
    query = State()
    results = State()
    country = State()  # D2: ввод страны для фильтра


# ---------------------------------------------------------------- профиль рекрутера


@router.message(RecW.name, TEXT)
async def rec_name(m: Message, state: FSMContext):
    await state.update_data(rec_name=m.text.strip()[:120])
    await state.set_state(RecW.company)
    await m.answer(texts.REC_COMPANY, reply_markup=skip_kb("skip:rec_company"))


@router.message(RecW.name)
async def rec_name_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(RecW.company, TEXT_OR_SKIP)
async def rec_company(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    if text and not text.startswith("/skip"):
        await state.update_data(rec_company=text[:120])
    await _go_rec_about(m, state)


@router.callback_query(RecW.company, F.data == "skip:rec_company")
async def skip_rec_company(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await _go_rec_about_cb(cb, state)


@router.message(RecW.company)
async def rec_company_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(RecW.about, TEXT_OR_SKIP)
async def rec_about(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    if text and not text.startswith("/skip"):
        await state.update_data(rec_about=text[:2000])
    await state.set_state(RecW.contact)
    current = f"@{m.from_user.username}" if m.from_user.username else "—"
    await m.answer(texts.REC_CONTACT.format(current=current))


@router.callback_query(RecW.about, F.data == "skip:rec_about")
async def skip_rec_about(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(RecW.contact)
    current = f"@{cb.from_user.username}" if cb.from_user.username else "—"
    await cb.message.answer(texts.REC_CONTACT.format(current=current))


@router.message(RecW.about)
async def rec_about_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(RecW.contact, TEXT_OR_SKIP)
async def rec_contact(m: Message, state: FSMContext, ctx: Ctx, session):
    """Контакт рекрутера: @username или ссылка t.me/... (валидация B3 —
    раньше из ссылки собирался кривой t.me/https://t.me/...).

    v1.2: у нового рекрутера профиль создаётся неактивным и уходит админу
    в предложку — доступ к анкетам кандидатов (поиск, контакты, CV/видео)
    открывается только после одобрения. Повторное сохранение существующего
    профиля через визард (или правка полей из настроек) активацию не
    переспрашивает."""
    contact = (m.text or "").strip()
    if contact.startswith("/skip"):
        contact = f"@{m.from_user.username}" if m.from_user.username else ""
    normalized = normalize_tg_contact(contact)
    if normalized is None:
        await m.answer(texts.CONTACT_INVALID)
        return
    data = await state.get_data()
    existed = await repo.get_recruiter(session, m.from_user.id)
    is_admin = ctx.cfg.is_admin(m.from_user.id)
    rec = await repo.set_recruiter(
        session, m.from_user.id,
        display_name=data.get("rec_name", ""),
        company=data.get("rec_company", ""),
        about=data.get("rec_about", ""),
        contact=("@" + normalized[0])[:120],
        # v1.2: только что созданный профиль ждёт модерации; админ активен сразу
        active=(existed.active if existed else bool(is_admin)))
    await state.clear()
    await session.commit()
    # v2.2 T5: роль «оба» — визард рекрутера закончен; если анкета
    # кандидата осталась пустой (быстрый старт), сейчас самое время
    # предложить её заполнить (вакансии + предложение)
    from app.handlers.candidate import maybe_offer_candidate_extra
    await maybe_offer_candidate_extra(m, ctx, session, m.from_user.id)
    if existed is not None or is_admin:
        await m.answer(texts.REC_DONE)
        return
    await m.answer(texts.REC_QUEUED)
    await _send_recruiter_mod_card(ctx, session, rec, m.from_user)


async def _send_recruiter_mod_card(ctx: Ctx, session, rec, tg_user) -> None:
    """Карточка нового рекрутера админу в предложку (v1.2): данные профиля
    + кнопки «Активировать/Отклонить» (recmod:<uid>:ok|no)."""
    who = html.quote((rec.display_name or "").strip() or "—")
    company = html.quote((rec.company or "").strip() or "—")
    about = html.quote((rec.about or "").strip()[:300] or "—")
    uname = f"@{tg_user.username}" if tg_user.username else "нет"
    text = (
        "🧑‍💼 <b>Новый рекрутер ждёт активации</b>\n\n"
        f"👤 {who} ({html.quote(uname)}) · <code>{rec.user_id}</code>\n"
        f"🏢 {company}\n"
        f"✉️ {html.quote(rec.contact or '—')}\n"
        f"📝 {about}"
    )
    try:
        await ctx.admin_bot.send_message(
            ctx.cfg.admin_chat_id, text, parse_mode="HTML",
            reply_markup=recmod_kb(rec.user_id))
    except Exception as e:  # noqa: BLE001 — карточка не ломает онбординг
        log.warning("Карточка модерации рекрутера %s не ушла: %s",
                    rec.user_id, e)


@router.message(RecW.contact)
async def rec_contact_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def _go_rec_about(m: Message, state: FSMContext):
    await state.set_state(RecW.about)
    await m.answer(texts.REC_ABOUT, reply_markup=skip_kb("skip:rec_about"))


async def _go_rec_about_cb(cb: CallbackQuery, state: FSMContext):
    await state.set_state(RecW.about)
    await cb.message.answer(texts.REC_ABOUT, reply_markup=skip_kb("skip:rec_about"))


# ---------------------------------------------------------------- публикация вакансии


async def _wizard_busy(m: Message, state: FSMContext) -> bool:
    """Посреди визарда? Не hijack'аем его новой анкетой.

    Состояния Search.* занятостью не считаются: после поиска или «Избранного»
    они остаются висеть и раньше блокировали /post, /search и меню.
    """
    current = await state.get_state()
    if current is None or current in (Search.query.state, Search.results.state):
        return False
    await m.answer(texts.WIZARD_BUSY)
    return True



async def _refuse_if_over_limit(m: Message, session, ctx: Ctx, uid: int) -> bool:
    """C2.1: лимиты публикаций. True = отказали (ответ уже отправлен).

    Не больше RECRUITER_MAX_PENDING в модерации и не больше
    RECRUITER_MAX_PER_DAY отправок за 24 часа. Админ без лимитов.
    Закрытые (closed) вакансии не в счёт.
    """
    if ctx.cfg.is_admin(uid):
        return False
    pending = await repo.count_recruiter_pending(session, uid)
    if pending >= ctx.cfg.recruiter_max_pending:
        await m.answer(texts.VAC_LIMIT_PENDING.format(
            pending=pending, max=ctx.cfg.recruiter_max_pending))
        return True
    submitted = await repo.count_recruiter_submitted(session, uid, hours=24)
    if submitted >= ctx.cfg.recruiter_max_per_day:
        await m.answer(texts.VAC_LIMIT_DAY.format(
            sent=submitted, max=ctx.cfg.recruiter_max_per_day))
        return True
    return False


async def start_post_flow(m: Message, state: FSMContext, session, ctx: Ctx):
    """Общий вход в публикацию вакансии: /post и кнопка «📋 Разместить»."""
    if await _wizard_busy(m, state):
        return
    rec = await repo.get_recruiter(session, m.from_user.id)
    if not rec:
        await state.set_state(RecW.name)
        await m.answer("Сначала короткий профиль рекрутера.\n\n" + texts.REC_NAME)
        return
    # v1.2: пока профиль не активирован, вакансии не принимаем — так проще,
    # чем модерировать вакансии несуществующего рекрутера
    if not rec.active and not ctx.cfg.is_admin(m.from_user.id):
        await m.answer(texts.REC_PENDING)
        return
    if await _refuse_if_over_limit(m, session, ctx, m.from_user.id):
        return
    await state.set_state(VacW.mode)
    await m.answer(texts.VAC_MODE, reply_markup=vac_mode_kb())


@router.message(Command("post"))
async def cmd_post(m: Message, state: FSMContext, session, ctx: Ctx):
    await start_post_flow(m, state, session, ctx)


@router.callback_query(F.data == "post:start")
async def post_start(cb: CallbackQuery, state: FSMContext, session, ctx: Ctx):
    """Кнопка меню «Разместить вакансию» (P0-3: раньше не обрабатывалась)."""
    await cb.answer()
    if await _wizard_busy(cb.message, state):
        return
    rec = await repo.get_recruiter(session, cb.from_user.id)
    if not rec:
        await state.set_state(RecW.name)
        await cb.message.answer("Сначала короткий профиль рекрутера.\n\n" + texts.REC_NAME)
        return
    if await _refuse_if_over_limit(cb.message, session, ctx, cb.from_user.id):
        return
    await state.set_state(VacW.mode)
    await cb.message.answer(texts.VAC_MODE, reply_markup=vac_mode_kb())


@router.callback_query(VacW.mode, F.data.in_(("vmode:text", "vmode:steps")))
async def vac_mode(cb: CallbackQuery, state: FSMContext):
    """C1: выбор способа публикации — текст целиком или по шагам."""
    await cb.answer()
    if cb.data == "vmode:text":
        await state.set_state(VacW.paste)
        await cb.message.answer(texts.VAC_PASTE)
        return
    await state.set_state(VacW.title)
    await cb.message.answer(texts.VAC_TITLE)


# --- C1: быстрая публикация текстом целиком ---

QUICK_TEXT_MIN = 100


def _quick_pv(data: dict, user_id: int):
    """Собрать ParsedVacancy из вставленного текста (+оверрайды заголовка
    и контакта из FSM).

    B5: external_id — uuid4, а не crc32 текста (28 бит, коллизии):
    исправленная после отказа вакансия больше не получает тот же id."""
    text = data.get("v_fulltext", "")
    pv = parse_vacancy_text(
        text, source="recruiter",
        external_id=f"recruiter:{user_id}:{uuid.uuid4().hex[:16]}")
    if data.get("v_title"):
        pv.title = data["v_title"][:200]
    if data.get("v_contact"):
        username = data["v_contact"].lstrip("@")
        pv.contacts = [TGContact("username", username, f"@{username}",
                                 f"https://t.me/{username}")]
    return pv


def _preview_card(pv) -> str:
    """Превью-карточка без записи в БД (объект Vacancy вне сессии)."""
    from app.models import Vacancy

    primary = pv.primary_contact
    v = Vacancy(
        title=(pv.title or "")[:250], company=(pv.company or "")[:120],
        salary=(pv.salary or "")[:120], work_format=pv.work_format[:60],
        employment=pv.employment[:60], grade=pv.grade or "",
        location=(pv.location or "")[:120], description=pv.description or "",
        skills=list(pv.skills or [])[:10],
        contact_kind=primary.kind if primary else "",
        contact_value=primary.value if primary else "",
        contact_display=(primary.display if primary else "")[:120],
        contact_url=(primary.url if primary else "")[:250],
        posted_at=utcnow())
    return vacancy_card_html(v, 0)


@router.message(VacW.paste, TEXT)
async def vac_paste(m: Message, state: FSMContext):
    """Текст вакансии целиком (не менее 100 символов) -> разбор -> превью."""
    text = m.text.strip()
    if len(text) < QUICK_TEXT_MIN:
        await m.answer(texts.VAC_PASTE_TOO_SHORT.format(min=QUICK_TEXT_MIN))
        return
    await state.update_data(v_fulltext=text[:6000], v_title="", v_contact="")
    data = await state.get_data()
    pv = _quick_pv(data, m.from_user.id)
    if not (pv.primary_contact and pv.primary_contact.is_personal):
        # контакта в тексте нет — спросим отдельным шагом (валидация B3)
        await state.set_state(VacW.qcontact)
        await m.answer(texts.VAC_QUICK_CONTACT)
        return
    await state.set_state(VacW.preview)
    await m.answer(texts.VAC_PREVIEW)
    await m.answer(_preview_card(pv), reply_markup=vac_preview_kb())


@router.message(VacW.paste)
async def vac_paste_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(VacW.qcontact, TEXT)
async def vac_quick_contact(m: Message, state: FSMContext):
    normalized = normalize_tg_contact((m.text or "").strip())
    if normalized is None:
        await m.answer(texts.CONTACT_INVALID)
        return
    await state.update_data(v_contact="@" + normalized[0])
    data = await state.get_data()
    pv = _quick_pv(data, m.from_user.id)
    await state.set_state(VacW.preview)
    await m.answer(texts.VAC_PREVIEW)
    await m.answer(_preview_card(pv), reply_markup=vac_preview_kb())


@router.message(VacW.qcontact)
async def vac_quick_contact_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.callback_query(VacW.preview, F.data.in_(("vp:go", "vp:title",
                                                 "vp:cancel")))
async def vac_preview_action(cb: CallbackQuery, state: FSMContext, session,
                             ctx: Ctx):
    """C1: действия на превью — отправить / поправить заголовок / отмена."""
    await cb.answer()
    if cb.data == "vp:cancel":
        await state.clear()
        await cb.message.answer(texts.CANCELLED)
        return
    if cb.data == "vp:title":
        await state.set_state(VacW.qtitle)
        await cb.message.answer(texts.VAC_QUICK_TITLE)
        return
    # vp:go — отправка в модерацию (лимиты C2 + общий путь вставки)
    if await _refuse_if_over_limit(cb.message, session, ctx, cb.from_user.id):
        return
    data = await state.get_data()
    pv = _quick_pv(data, cb.from_user.id)
    # v1.4: антискам — тот же порог, что и у пошагового пути (_submit_vacancy)
    if await _refuse_if_scam(cb.message, ctx, pv.title or "",
                             pv.description or ""):
        await state.clear()
        return
    v = await repo.insert_parsed_vacancy(
        session, pv, ttl_days=ctx.cfg.vacancy_ttl_days,
        author_user_id=cb.from_user.id)
    if v:
        await cb.message.answer(texts.VAC_SUBMITTED)
    else:
        await _answer_duplicate(cb.message, session, ctx, pv)
    await state.clear()


@router.message(VacW.qtitle, TEXT)
async def vac_quick_title(m: Message, state: FSMContext):
    """Новый заголовок для превью (C1: «Поправить заголовок»)."""
    await state.update_data(v_title=(m.text or "").strip()[:200])
    data = await state.get_data()
    pv = _quick_pv(data, m.from_user.id)
    await state.set_state(VacW.preview)
    await m.answer(texts.VAC_PREVIEW)
    await m.answer(_preview_card(pv), reply_markup=vac_preview_kb())


@router.message(VacW.qtitle)
async def vac_quick_title_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)



@router.message(VacW.title, TEXT)
async def vac_title(m: Message, state: FSMContext):
    await state.update_data(v_title=m.text.strip()[:200])
    await state.set_state(VacW.company)
    await m.answer(texts.VAC_COMPANY, reply_markup=skip_kb("skip:vac_company"))


@router.message(VacW.title)
async def vac_title_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(VacW.company, TEXT_OR_SKIP)
async def vac_company(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    if text and not text.startswith("/skip"):
        await state.update_data(v_company=text[:120])
    await _go_vac_salary(m, state)


@router.callback_query(VacW.company, F.data == "skip:vac_company")
async def skip_vac_company(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await _go_vac_salary_cb(cb, state)


@router.message(VacW.company)
async def vac_company_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(VacW.salary, TEXT_OR_SKIP)
async def vac_salary(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    if text and not text.startswith("/skip"):
        await state.update_data(v_salary=text[:120])
    await _go_vac_location(m, state)


@router.callback_query(VacW.salary, F.data == "skip:vac_salary")
async def skip_vac_salary(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await _go_vac_location_cb(cb, state)


@router.message(VacW.salary)
async def vac_salary_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(VacW.location, TEXT_OR_SKIP)
async def vac_location(m: Message, state: FSMContext):
    text = (m.text or "").strip()
    if text and not text.startswith("/skip"):
        await state.update_data(v_location=text[:120])
    await state.set_state(VacW.format)
    await m.answer(texts.VAC_FORMAT, reply_markup=format_kb())


@router.callback_query(VacW.location, F.data == "skip:vac_location")
async def skip_vac_location(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(VacW.format)
    await cb.message.answer(texts.VAC_FORMAT, reply_markup=format_kb())


@router.message(VacW.location)
async def vac_location_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def _go_vac_salary(m: Message, state: FSMContext):
    await state.set_state(VacW.salary)
    await m.answer(texts.VAC_SALARY, reply_markup=skip_kb("skip:vac_salary"))


async def _go_vac_salary_cb(cb: CallbackQuery, state: FSMContext):
    await state.set_state(VacW.salary)
    await cb.message.answer(texts.VAC_SALARY, reply_markup=skip_kb("skip:vac_salary"))


async def _go_vac_location(m: Message, state: FSMContext):
    await state.set_state(VacW.location)
    await m.answer(texts.VAC_LOCATION, reply_markup=skip_kb("skip:vac_location"))


async def _go_vac_location_cb(cb: CallbackQuery, state: FSMContext):
    await state.set_state(VacW.location)
    await cb.message.answer(texts.VAC_LOCATION, reply_markup=skip_kb("skip:vac_location"))


@router.callback_query(VacW.format, F.data.startswith("vfm:"))
async def vac_format(cb: CallbackQuery, state: FSMContext):
    fmt = cb.data.split(":")[1]
    if fmt != "skip":
        await state.update_data(v_format=fmt)
    await state.set_state(VacW.level)
    await cb.answer()
    await cb.message.answer(texts.VAC_LEVEL, reply_markup=vac_level_kb())


@router.callback_query(VacW.level, F.data.startswith("vlv:"))
async def vac_level(cb: CallbackQuery, state: FSMContext):
    grade = cb.data.split(":")[1]
    if grade != "skip":
        await state.update_data(v_grade=grade)
    await state.set_state(VacW.desc)
    await cb.answer()
    await cb.message.answer(texts.VAC_DESC)


@router.message(VacW.desc, TEXT)
async def vac_desc(m: Message, state: FSMContext, session):
    # v1.9 T2: порог — общая константа QUICK_TEXT_MIN (был литерал 100)
    if len(m.text.strip()) < QUICK_TEXT_MIN:
        await m.answer(f"Описание слишком короткое — кандидаты хотят подробностей "
                       f"(минимум {QUICK_TEXT_MIN} символов).")
        return
    rec = await repo.get_recruiter(session, m.from_user.id)
    data = await state.get_data()
    data["v_desc"] = m.text.strip()[:6000]
    await state.set_data(data)
    await state.set_state(VacW.contact)
    await m.answer(texts.VAC_CONTACT.format(current=rec.contact if rec else "—"),
                   reply_markup=skip_kb("skip:vac_contact"))


@router.message(VacW.desc)
async def vac_desc_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


@router.message(VacW.contact, TEXT_OR_SKIP)
async def vac_contact(m: Message, state: FSMContext, session, ctx: Ctx):
    contact = (m.text or "").strip()
    rec = await repo.get_recruiter(session, m.from_user.id)
    if contact.startswith("/skip"):
        contact = rec.contact if rec else ""
    normalized = normalize_tg_contact(contact)
    if normalized is None:
        await m.answer(texts.CONTACT_INVALID)
        return
    data = await state.get_data()
    data["v_contact"] = "@" + normalized[0]
    await state.set_data(data)
    await state.clear()
    await _submit_vacancy(m, session, ctx, m.from_user.id, data)


@router.callback_query(VacW.contact, F.data == "skip:vac_contact")
async def skip_vac_contact(cb: CallbackQuery, state: FSMContext, session, ctx: Ctx):
    """Пропуск контакта вакансии: берётся контакт профиля рекрутера."""
    await cb.answer()
    rec = await repo.get_recruiter(session, cb.from_user.id)
    contact = rec.contact if rec else ""
    normalized = normalize_tg_contact(contact) if contact else None
    if normalized is None:
        await cb.message.answer("Нужен контакт для откликов (@username).")
        return
    data = await state.get_data()
    data["v_contact"] = "@" + normalized[0]
    await state.set_data(data)
    await state.clear()
    await _submit_vacancy(cb.message, session, ctx, cb.from_user.id, data)


@router.message(VacW.contact)
async def vac_contact_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def _refuse_if_scam(m: Message, ctx: Ctx, title: str, body: str) -> bool:
    """v1.4: эвристический антискам для вакансий рекрутеров (заголовок + текст).

    True = отказали (ответ уже отправлен, вставки не будет). Лимит
    рекрутера при этом не тратится: счётчик считает вставленные строки,
    а строки в БД нет."""
    verdict = scam_check(f"{title}\n{body}")
    if ctx.cfg.scam_filter_enabled and verdict.score >= SCAM_BLOCK_SCORE:
        await m.answer(texts.VAC_SCAM_REFUSED)
        return True
    return False


async def _submit_vacancy(m: Message, session, ctx: Ctx, user_id: int, data: dict):
    """Сборка вакансии рекрутера и постановка в очередь модерации.

    Вакансии рекрутеров всегда идут в модерацию (без автоодобрения):
    контакт и содержимое проверяет админ. B5: external_id — uuid4, чтобы
    исправленная версия после отказа/закрытия не считалась дублем.
    v1.4: эвристический антискам — при score ≥ SCAM_BLOCK_SCORE вакансия
    не вставляется (лимит рекрутера при этом не тратится)."""
    body = data.get("v_desc", "")
    title = data.get("v_title", "")
    if await _refuse_if_scam(m, ctx, title, body):
        return
    lines = [title]
    if data.get("v_company"):
        lines.append(f"Компания: {data['v_company']}")
    if data.get("v_salary"):
        lines.append(f"Зарплата: {data['v_salary']}")
    if data.get("v_location"):
        lines.append(f"Локация: {data['v_location']}")
    lines.append("")
    lines.append(body)
    lines.append("")
    lines.append(f"Контакт: {data.get('v_contact', '')}")

    pv = parse_vacancy_text(
        "\n".join(lines),
        source="recruiter",
        external_id=f"recruiter:{user_id}:{uuid.uuid4().hex[:16]}",
    )
    pv.title = title
    if data.get("v_company"):
        pv.company = data["v_company"]
    if data.get("v_format"):
        pv.work_format = data["v_format"]
    if data.get("v_grade"):
        pv.grade = data["v_grade"]
    if data.get("v_location"):
        pv.location = data["v_location"]
    contact_username = (data.get("v_contact") or "").lstrip("@")
    pv.contacts = [TGContact("username", contact_username,
                              f"@{contact_username}",
                              f"https://t.me/{contact_username}")]
    v = await repo.insert_parsed_vacancy(
        session, pv, ttl_days=ctx.cfg.vacancy_ttl_days,
        author_user_id=user_id)
    if v:
        await m.answer(texts.VAC_SUBMITTED)
    else:
        await _answer_duplicate(m, session, ctx, pv)


async def _answer_duplicate(m: Message, session, ctx: Ctx, pv) -> None:
    """B5: объяснить рекрутеру, почему вакансия не принята. Живой дубликат
    (pending/approved того же содержимого) — «уже опубликована или ждёт
    модерации», прочее (например, чужая отклонённая) — прежний текст."""
    live = await repo.find_live_duplicate(
        session, pv, ttl_days=ctx.cfg.vacancy_ttl_days)
    if live is not None:
        await m.answer(texts.VAC_DUP_LIVE)
    else:
        await m.answer("Такая вакансия уже отправлена ранее.")


# ---------------------------------------------------------------- мои вакансии

MYVAC_PAGE_SIZE = 10

# C1: продление доступно с 14-дневного возраста вакансии
MYVAC_EXTEND_AFTER_DAYS = 14

_VAC_STATUS = {
    "pending": "⏳ на модерации",
    "approved": "✅ опубликована",
    "rejected": "❌ отклонена",
    "closed": "🛑 снята с публикации",
    "hidden": "🚫 скрыта по жалобам",
}


async def _show_my_vacancies(m: Message, session, user_id: int,
                             offset: int = 0, *,
                             max_extensions: int = 2) -> None:
    """C2.2: список вакансий рекрутера — до 10 на страницу, у pending и
    approved кнопка «Снять с публикации», у отклонённых — причина.

    C1: у approved-вакансий старше 14 дней с неизрасходованными
    продлениями — кнопка «Продлить на 21 день» (ext:<id>)."""
    vacs, total = await repo.recruiter_vacancies(
        session, user_id, limit=MYVAC_PAGE_SIZE, offset=offset)
    if not vacs:
        # v2.5: CTA из пустого экрана — сразу к созданию первой вакансии
        await m.answer(
            texts.MYVAC_EMPTY,
            reply_markup=_kb([[cbb("📋 Разместить первую", "post:start")]]))
        return
    # v1.4: счётчик откликов по вакансиям текущей страницы (один запрос)
    app_counts = await repo.application_counts(session, [v.id for v in vacs])
    lines = [f"📂 <b>Мои вакансии</b> (всего {total})\n"]
    for v in vacs:
        when = v.created_at.strftime("%d.%m.%Y") if v.created_at else ""
        ln = (f"• {html.quote(v.title[:60])} — "
              f"{_VAC_STATUS.get(v.status, v.status)} · {when}")
        apps = app_counts.get(v.id, 0)
        if apps > 0:
            ln += f" · 📨 {apps}"
        if v.status == "rejected" and v.rejection_note:
            ln += f"\n  Причина: {html.quote(v.rejection_note)}"
        lines.append(ln)
    rows: list[list] = []
    ext_border = utcnow() - timedelta(days=MYVAC_EXTEND_AFTER_DAYS)
    for v in vacs:
        row: list = []
        if v.status in ("pending", "approved"):
            row.append(cbb(f"🛑 {v.title[:28]}", f"myvac:close:{v.id}"))
            if (v.status == "approved" and v.posted_at
                    and v.posted_at <= ext_border
                    and (v.extensions or 0) < max_extensions):
                row.append(cbb("🔄 Продлить", f"ext:{v.id}"))
        # v1.8 T6: отклики по вакансии — список кандидатов с решениями
        if app_counts.get(v.id, 0) > 0:
            row.append(cbb(f"📨 Отклики ({app_counts[v.id]})",
                           f"myvac:apps:{v.id}:0"))
        if row:
            rows.append(row)
    nav = []
    if offset > 0:
        nav.append(cbb("‹ Назад", f"myvac:page:{max(0, offset - MYVAC_PAGE_SIZE)}"))
    if offset + MYVAC_PAGE_SIZE < total:
        nav.append(cbb("Ещё ›", f"myvac:page:{offset + MYVAC_PAGE_SIZE}"))
    if nav:
        rows.append(nav)
    await m.answer("\n".join(lines), reply_markup=_kb(rows) if rows else None)



@router.message(Command("myvacancies"))
async def my_vacancies_cmd(m: Message, session, ctx: Ctx):
    await _show_my_vacancies(
        m, session, m.from_user.id,
        max_extensions=ctx.cfg.vacancy_max_extensions)


@router.callback_query(F.data.startswith("myvac:"))
async def my_vacancies_cb(cb: CallbackQuery, session, ctx: Ctx):
    """myvac:open | myvac:page:<offset> | myvac:close:<id> (C2.2) |
    myvac:apps:<vid>:<offset> — отклики на вакансию (v1.8 T6)."""
    parts = cb.data.split(":")
    action = parts[1] if len(parts) > 1 else "open"
    if action == "close":
        vid = int(parts[2])
        v = await repo.close_recruiter_vacancy(session, cb.from_user.id, vid)
        if v is None:
            await cb.answer("Не найдена или уже закрыта", show_alert=True)
            return
        await cb.answer("Вакансия снята с публикации")
        await cb.message.answer(texts.MYVAC_CLOSED.format(title=html.quote(v.title[:60])))
        return
    if action == "apps":
        # v1.8 T6: список откликнувшихся с кнопками решений
        try:
            vid = int(parts[2]) if len(parts) > 2 else 0
            offset = int(parts[3]) if len(parts) > 3 else 0
        except ValueError:
            await cb.answer()
            return
        await cb.answer()
        await _show_vacancy_applications(
            cb.message, session, ctx, cb.from_user.id, vid, offset)
        return
    await cb.answer()
    offset = int(parts[2]) if action == "page" and len(parts) > 2 else 0
    await _show_my_vacancies(
        cb.message, session, cb.from_user.id, offset,
        max_extensions=ctx.cfg.vacancy_max_extensions)


async def _show_vacancy_applications(m: Message, session, ctx: Ctx,
                                     recruiter_id: int, vid: int,
                                     offset: int) -> None:
    """v1.8 T6: откликнувшиеся на вакансию — карточки со статусами.

    Доступ — автор вакансии или админ. Показ карточки переводит статус
    new → viewed; под карточками кнопки «Пригласить/Отказать», пока
    решение не принято. Пагинация по SEARCH_PAGE_SIZE."""
    v = await repo.get_vacancy(session, vid)
    if (v is None or v.author_user_id is None
            or (v.author_user_id != recruiter_id
                and not ctx.cfg.is_admin(recruiter_id))):
        await m.answer(texts.APP_NO_ACCESS)
        return
    cands, statuses, total = await repo.vacancy_applications(
        session, vid, limit=ctx.cfg.search_page_size, offset=offset)
    if not cands and offset == 0:
        await m.answer(texts.VAC_APPS_EMPTY)
        return
    await m.answer(texts.VAC_APPS_HEADER.format(
        title=html.quote((v.title or "")[:60]), total=total))
    for c in cands:
        status = statuses.get(c.user_id, "new")
        if status == "new":
            # показ карточки — рекрутер увидел отклик
            await repo.set_application_status(session, vid, c.user_id, "viewed")
            status = "viewed"
        await send_candidate_card(ctx.bot, session, recruiter_id, c,
                                  viewer_id=recruiter_id)
        await m.answer(
            texts.APP_STATUS_TITLES.get(status, status),
            reply_markup=(application_decision_kb(vid, c.user_id)
                          if status in ("new", "viewed") else None))
        await asyncio.sleep(ctx.cfg.send_delay)
    nav = []
    if offset > 0:
        nav.append(cbb("‹ Назад",
                       f"myvac:apps:{vid}:{max(0, offset - ctx.cfg.search_page_size)}"))
    if offset + ctx.cfg.search_page_size < total:
        nav.append(cbb("Ещё ›",
                       f"myvac:apps:{vid}:{offset + ctx.cfg.search_page_size}"))
    if nav:
        await m.answer(f"Отклики: {total}", reply_markup=_kb([nav]))


@router.callback_query(F.data.startswith("appl:"))
async def application_decide_cb(cb: CallbackQuery, session, ctx: Ctx):
    """v1.8 T6: решение рекрутера по отклику — appl:inv|dec:<vid>:<uid>.

    Доступ — автор вакансии или админ. Повторное решение не проходит
    (статусы invited/declined терминальны). При успехе сообщение
    дополняется вердиктом, кандидат получает уведомление."""
    parts = (cb.data or "").split(":")
    if len(parts) != 4 or parts[1] not in ("inv", "dec"):
        await cb.answer()
        return
    try:
        vid, uid = int(parts[2]), int(parts[3])
    except ValueError:
        await cb.answer()
        return
    v = await repo.get_vacancy(session, vid)
    if (v is None or v.author_user_id is None
            or (v.author_user_id != cb.from_user.id
                and not ctx.cfg.is_admin(cb.from_user.id))):
        await cb.answer(texts.APP_NO_ACCESS, show_alert=True)
        return
    status = "invited" if parts[1] == "inv" else "declined"
    if not await repo.set_application_status(session, vid, uid, status):
        await cb.answer(texts.APP_DECIDED_ALREADY, show_alert=True)
        return
    await cb.answer()
    # уведомление дополняется вердиктом, кнопки снимаются
    suffix = (texts.APP_INVITED_SUFFIX if status == "invited"
              else texts.APP_DECLINED_SUFFIX)
    try:
        await cb.message.edit_text(
            cb.message.html_text + "\n\n" + suffix,
            parse_mode="HTML", reply_markup=None)
    except Exception:  # noqa: BLE001 — сообщение могли удалить руками
        pass
    title_q = html.quote((v.title or "")[:80])
    try:
        template = (texts.VAC_APPLY_INVITED if status == "invited"
                    else texts.VAC_APPLY_DECLINED)
        await ctx.bot.send_message(uid, template.format(title=title_q),
                                   parse_mode="HTML")
    except TelegramForbiddenError:
        # кандидат закрыл чат с ботом — решение сохраняется, доставки нет
        await repo.mark_blocked(session, uid)
        log.info("Уведомление об отклике: кандидат %s недоступен (Forbidden)",
                 uid)


@router.callback_query(F.data.startswith("ext:"))
async def extend_vacancy_cb(cb: CallbackQuery, session, ctx: Ctx):
    """C1: «Продлить на 21 день» — сдвигает posted_at (TTL заново), не
    трогая approved_at (без повторной рассылки)."""
    vid = int(cb.data.split(":")[1])
    v = await repo.extend_recruiter_vacancy(
        session, cb.from_user.id, vid, ttl_days=ctx.cfg.vacancy_ttl_days,
        max_extensions=ctx.cfg.vacancy_max_extensions)
    if v is None:
        await cb.answer("Не найдена, не ваша или продления исчерпаны",
                        show_alert=True)
        return
    await cb.answer()
    await cb.message.answer(texts.MYVAC_EXTENDED.format(
        title=html.quote(v.title[:60]), days=ctx.cfg.vacancy_ttl_days))


# ---------------------------------------------------------------- поиск кандидатов


def _filters_line(data: dict) -> str:
    """D3: строка активных фильтров — текстом над клавиатурой поиска."""
    parts = []
    if data.get("f_role"):
        parts.append("роль=" + ROLES_BY_SLUG[data["f_role"]].title)
    if data.get("f_level"):
        from app.parsing import GRADE_TITLES
        parts.append("уровень=" + GRADE_TITLES.get(data["f_level"],
                                                   data["f_level"]))
    if data.get("f_country"):
        parts.append("страна=" + data["f_country"])
    if data.get("f_photo"):
        parts.append("только с фото")
    return ("Фильтры: " + ", ".join(parts)) if parts else "Фильтры не заданы"


def _search_screen(data: dict) -> str:
    return _filters_line(data) + "\n\n" + texts.SEARCH_ASK


async def start_search_flow(m: Message, state: FSMContext, session, ctx: Ctx):
    """Общий вход в поиск кандидатов: /search и кнопка «🔍 Кандидаты».

    v1.2: профиль на модерации — в поиск не пускаем."""
    if await _wizard_busy(m, state):
        return
    rec = await repo.get_recruiter(session, m.from_user.id)
    if not rec:
        await state.set_state(RecW.name)
        await m.answer("Поиск кандидатов доступен рекрутерам. Сначала короткий "
                       "профиль.\n\n" + texts.REC_NAME)
        return
    if not rec.active and not ctx.cfg.is_admin(m.from_user.id):
        await m.answer(texts.REC_PENDING)
        return
    await state.set_state(Search.query)
    await state.update_data(f_role="", f_level="", f_country="", f_photo=False)
    await m.answer(_search_screen({}), reply_markup=search_filters_kb())


@router.message(Command("search"))
async def cmd_search(m: Message, state: FSMContext, session, ctx: Ctx):
    await start_search_flow(m, state, session, ctx)


@router.callback_query(F.data == "search:start")
async def search_start(cb: CallbackQuery, state: FSMContext, session, ctx: Ctx):
    await cb.answer()
    rec = await repo.get_recruiter(session, cb.from_user.id)
    if rec is None:
        await state.set_state(RecW.name)
        await cb.message.answer("Поиск кандидатов доступен рекрутерам. Сначала "
                                "короткий профиль.\n\n" + texts.REC_NAME)
        return
    # v1.2: новый рекрутер ждёт модерации — анкеты кандидатов пока недоступны
    if not rec.active and not ctx.cfg.is_admin(cb.from_user.id):
        await cb.message.answer(texts.REC_PENDING)
        return
    await state.set_state(Search.query)
    await state.update_data(f_role="", f_level="", f_country="", f_photo=False)
    await cb.message.answer(_search_screen({}), reply_markup=search_filters_kb())


@router.callback_query(Search.query, F.data.startswith("sf:"))
async def search_filter(cb: CallbackQuery, state: FSMContext, ctx: Ctx,
                        session):
    """Фильтры поиска (D1/D2/D3): go — поиск без слов, country — ввод страны,
    reset — сброс (включая страну), photo — только с фото."""
    from app.handlers.common import safe_edit

    action = cb.data.split(":")[1]
    data = await state.get_data()
    if action == "go":
        # D1: поиск только по фильтрам, без ключевых слов
        await cb.answer()
        await _run_search(cb.message, ctx, session, state, [], cb.from_user.id)
        return
    if action == "photo":
        data["f_photo"] = not data.get("f_photo", False)
        await state.update_data(f_photo=data["f_photo"])
        await cb.answer("Только с фото: " + ("да" if data["f_photo"] else "нет"))
        await safe_edit(cb, _search_screen(data), reply_markup=search_filters_kb())
        return
    if action == "reset":
        await state.update_data(f_role="", f_level="", f_country="",
                                f_photo=False)
        await cb.answer("Фильтры сброшены")
        await safe_edit(cb, _search_screen({}), reply_markup=search_filters_kb())
        return
    if action == "country":
        await cb.answer()
        await state.set_state(Search.country)
        await cb.message.answer(texts.SEARCH_COUNTRY_ASK)
        return
    if action == "role":
        await cb.answer()
        await cb.message.edit_reply_markup(
            reply_markup=_single_roles_kb(data.get("f_role", "")))
        return
    await cb.answer()
    await cb.message.edit_reply_markup(
        reply_markup=_single_levels_kb(data.get("f_level", "")))


def _single_roles_kb(selected: str):
    from app.keyboards import _kb, cb as _cbb
    from app.roles import ROLES
    rows = []
    row = []
    for r in ROLES:
        mark = "✓ " if r.slug == selected else ""
        row.append(_cbb(mark + r.title, f"sfr:{r.slug}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return _kb(rows)


def _single_levels_kb(selected: str):
    from app.keyboards import _kb, cb as _cbb
    from app.parsing import GRADE_TITLES
    rows = []
    row = []
    for code, title in GRADE_TITLES.items():
        mark = "✓ " if code == selected else ""
        row.append(_cbb(mark + title, f"sfl:{code}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return _kb(rows)


@router.callback_query(F.data.startswith("sfr:"))
async def sf_role(cb: CallbackQuery, state: FSMContext):
    from app.handlers.common import safe_edit

    slug = cb.data.split(":")[1]
    data = await state.get_data()
    current = data.get("f_role", "")
    new = "" if current == slug else slug
    await state.update_data(f_role=new)
    data["f_role"] = new
    await cb.answer("Роль-фильтр: " + (ROLES_BY_SLUG[slug].title
                                       if slug != current else "снят"))
    await safe_edit(cb, _search_screen(data), reply_markup=search_filters_kb())


@router.callback_query(F.data.startswith("sfl:"))
async def sf_level(cb: CallbackQuery, state: FSMContext):
    from app.handlers.common import safe_edit

    code = cb.data.split(":")[1]
    data = await state.get_data()
    current = data.get("f_level", "")
    new = "" if current == code else code
    await state.update_data(f_level=new)
    data["f_level"] = new
    await cb.answer()
    await safe_edit(cb, _search_screen(data), reply_markup=search_filters_kb())


@router.message(Search.country, TEXT_OR_SKIP)
async def sf_country_input(m: Message, state: FSMContext):
    """D2: страна фильтром поиска — сохраняем и возвращаемся к фильтрам."""
    text = (m.text or "").strip()
    country = "" if text.startswith("/skip") else text[:60]
    await state.update_data(f_country=country)
    await state.set_state(Search.query)
    data = await state.get_data()
    await m.answer(_search_screen(data), reply_markup=search_filters_kb())


@router.message(Search.country)
async def sf_country_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def _run_search(m: Message, ctx: Ctx, session, state: FSMContext,
                     words: list[str], user_id: int) -> None:
    """Поиск по словам + фильтрам (слова могут быть пустыми — D1)."""
    data = await state.get_data()
    cands = await repo.search_candidates(
        session, words,
        role=data.get("f_role", ""),
        level=data.get("f_level", ""),
        country=data.get("f_country", ""),
        only_photo=data.get("f_photo", False),
        limit=ctx.cfg.search_max_results)
    if not cands:
        await m.answer(
            texts.SEARCH_EMPTY,
            reply_markup=_kb([[cbb("🔍 Новый поиск", "search:start")]]))
        return
    ids = [c.user_id for c in cands]
    await state.set_state(Search.results)
    await state.update_data(result_ids=ids, offset=0)
    await _show_search_page(m, ctx, session, user_id, state, len(ids))


@router.message(Search.query, TEXT)
async def search_run(m: Message, state: FSMContext, ctx: Ctx, session):
    words = [w for w in (m.text or "").lower().replace(",", " ").split()
             if len(w) >= 2]
    await _run_search(m, ctx, session, state, words, m.from_user.id)


@router.message(Search.query)
async def search_query_invalid(m: Message):
    await m.answer(texts.NEED_TEXT)


async def _search_left_today(ctx: Ctx, session, user_id: int) -> int:
    """D5: сколько карточек кандидатов осталось на сегодня (админ — без лимита)."""
    if ctx.cfg.is_admin(user_id):
        return ctx.cfg.search_page_size  # админу хватает на страницу
    return ctx.cfg.search_daily_limit - await repo.search_shown_today(
        session, user_id)


async def _show_search_page(m: Message, ctx: Ctx, session, user_id: int,
                            state: FSMContext, total: int):
    data = await state.get_data()
    ids: list[int] = data.get("result_ids", [])
    offset: int = data.get("offset", 0)
    page_ids = ids[offset:offset + ctx.cfg.search_page_size]
    # D5: антискрейп — не больше SEARCH_DAILY_LIMIT карточек в сутки (МСК)
    left = await _search_left_today(ctx, session, user_id)
    if left <= 0:
        await m.answer(texts.SEARCH_LIMIT_REACHED)
        return
    page_ids = page_ids[:left]
    # v1.2: id в FSM могли устареть — кандидат мог скрыться от рекрутеров
    # (searchable=0), выключить анкету или заблокировать бота уже после
    # того, как попал в выдачу. Перепроверяем видимость: скрытые анкеты
    # не показываются и не списывают дневной бюджет.
    visible = await repo.visible_candidates(session, page_ids)
    shown = 0
    for c in visible:
        await send_candidate_card(ctx.bot, session, user_id, c, user_id)
        shown += 1
        await asyncio.sleep(ctx.cfg.send_delay)
    if shown and not ctx.cfg.is_admin(user_id):
        await repo.bump_search_counter(session, user_id, shown)
    # B9: сдвигаем ровно на просмотренные id — дневной лимит мог обрезать
    # страницу (остаток не потеряется), а скрытые анкеты пропускаем:
    # сдвиг по «показанным» зацикливал бы страницу на скрытом хвосте
    new_offset = offset + len(page_ids)
    await state.update_data(offset=new_offset)
    if new_offset < total:
        await m.answer(
            f"Найдено анкет: {total}",
            reply_markup=pager_kb("spg", offset, ctx.cfg.search_page_size,
                                  total, next_offset=new_offset))
    else:
        await m.answer(f"Найдено анкет: {total} — это всё. /search — новый поиск.")


@router.callback_query(Search.results, F.data.startswith("spg:"))
async def spg_page(cb: CallbackQuery, ctx: Ctx, session, state: FSMContext):
    offset = int(cb.data.split(":")[1])
    data = await state.get_data()
    ids: list[int] = data.get("result_ids", [])
    await state.update_data(offset=offset)
    await cb.answer()
    await _show_search_page(cb.message, ctx, session, cb.from_user.id, state, len(ids))


# ---------------------------------------------------------------- избранное


@router.message(Command("favorites"))
@router.callback_query(F.data.startswith("fav:"))
async def favorites(event, ctx: Ctx, session, state: FSMContext):
    m = event.message if isinstance(event, CallbackQuery) else event
    offset = 0
    if isinstance(event, CallbackQuery):
        await event.answer()
        offset = int(event.data.split(":")[1]) if ":" in event.data else 0
    cands = await repo.my_favorites(session, event.from_user.id)
    if not cands:
        await m.answer(
            texts.FAVORITES_EMPTY,
            reply_markup=_kb([[cbb("🔍 Поиск кандидатов", "search:start")]]))
        return
    await state.set_state(Search.results)  # пагинация избранного тем же состоянием
    await state.update_data(result_ids=[c.user_id for c in cands], offset=offset)
    page = cands[offset:offset + ctx.cfg.search_page_size]
    # D5: избранное тоже считается в дневном лимите просмотров анкет
    left = await _search_left_today(ctx, session, event.from_user.id)
    if left <= 0:
        await m.answer(texts.SEARCH_LIMIT_REACHED)
        return
    page = page[:left]
    shown = 0
    for c in page:
        await send_candidate_card(ctx.bot, session, event.from_user.id, c,
                                  event.from_user.id)
        shown += 1
        await asyncio.sleep(ctx.cfg.send_delay)
    if shown and not ctx.cfg.is_admin(event.from_user.id):
        await repo.bump_search_counter(session, event.from_user.id, shown)
    if offset + ctx.cfg.search_page_size < len(cands):
        await m.answer(
            f"В избранном: {len(cands)}",
            reply_markup=pager_kb("spg", offset, ctx.cfg.search_page_size, len(cands)))


# ---------------------------------------------------------------- карточка кандидата: лайк / CV / репорт


async def _recruiter_guard(cb: CallbackQuery, ctx: Ctx, session) -> bool:
    """Лайки/CV/репорты анкет — только активным рекрутерам (или админу).

    Подделать callback_data легко — без этой проверки любой верифицированный
    пользователь получал чужое CV.
    v1.2: у неактивного профиля свой текст — он не «не рекрутер», а «ещё
    не одобрен».
    """
    rec = await repo.get_recruiter(session, cb.from_user.id)
    if ctx.cfg.is_admin(cb.from_user.id):
        return True
    if rec and rec.active:
        return True
    if rec:  # профиль есть, но модерация ещё не прошла (v1.2)
        await cb.answer(texts.REC_PENDING, show_alert=True)
    else:
        await cb.answer(texts.RECRUITERS_ONLY, show_alert=True)
    return False


async def _target_guard(cb: CallbackQuery, session, cid: int) -> bool:
    """Анкета цели существует и открыта рекрутерам (v1.2: searchable —
    кандидат вправе скрыться от поиска/лайков/CV, не выключая ленту)."""
    cand = await repo.get_candidate(session, cid)
    if cand is None or not cand.active or not cand.searchable:
        await cb.answer(texts.CARD_UNAVAILABLE, show_alert=True)
        return False
    return True


@router.callback_query(F.data.startswith("liker:"))
async def like_resume(cb: CallbackQuery, ctx: Ctx, session):
    cid = int(cb.data.split(":")[1])
    if not await _recruiter_guard(cb, ctx, session):
        return
    if not await _target_guard(cb, session, cid):
        return
    liked, count = await repo.toggle_resume_like(session, cb.from_user.id, cid)
    if liked:
        await _notify_candidate_of_like(cb, ctx, session, cid)
    await cb.answer(f"❤️ {count}" if liked else "💔 Убрано из избранного")
    await _edit_resume_kb(cb, ctx, session, cid, count, liked)


def _rlike_day_key(recruiter_id: int) -> str:
    """Ключ дневного счётчика уведомлений рекрутера (дата по МСК)."""
    from app.repo import _msk_date

    return f"rlike_n:{recruiter_id}:{_msk_date()}"


async def _notify_candidate_of_like(cb: CallbackQuery, ctx: Ctx, session,
                                    cid: int) -> None:
    """Уведомление кандидату о лайке — ОДИН раз на пару рекрутер-кандидат
    (B2: снять и поставить лайк заново не повторяет уведомление; KV-ключ
    rlike_notified:<rid>:<cid>, значение — дата МСК: чистится уборкой kv
    через RLIKE_NOTIFY_TTL_DAYS). Плюс дневной лимит RESUME_LIKE_NOTIFY_PER_DAY
    на рекрутера (админ без лимита): сверх лимита лайк ставится, уведомления
    нет. В уведомлении — кнопка «Написать рекрутеру» (если контакт
    распознан) и строка с компанией."""
    rid = cb.from_user.id
    once_key = f"rlike_notified:{rid}:{cid}"
    if await repo.kv_get(session, once_key):
        return
    is_admin = ctx.cfg.is_admin(rid)
    if not is_admin:
        raw = await repo.kv_get(session, _rlike_day_key(rid))
        sent_today = int(raw) if raw and raw.isdigit() else 0
        if sent_today >= ctx.cfg.resume_like_notify_per_day:
            return  # лимит исчерпан: лайк сохранён, уведомление — нет
    rec = await repo.get_recruiter(session, rid)
    who = (rec.display_name if rec and rec.display_name
           else (cb.from_user.first_name or "Рекрутер"))
    company_line = ("\n🏢 Компания: " + html.quote(rec.company)
                    if rec and rec.company else "")
    contact_url = ""
    if rec and rec.contact:
        normalized = normalize_tg_contact(rec.contact)
        if normalized:
            contact_url = normalized[1]
    kb = None
    if contact_url:
        kb = _kb([[urlb("✉️ Написать рекрутеру", contact_url, style="primary")]])
    try:
        await ctx.bot.send_message(
            cid, texts.NOTIFY_RESUME_LIKE.format(
                who=html.quote(who), company_line=company_line),
            parse_mode="HTML", reply_markup=kb)
    except Exception as e:  # noqa: BLE001 — кандидат мог заблокировать бота
        log.debug("Уведомление о лайке не дошло: %s", e)
        return
    # счётчики двигаем только после успешной отправки
    if not is_admin:
        raw = await repo.kv_get(session, _rlike_day_key(rid))
        sent_today = int(raw) if raw and raw.isdigit() else 0
        await repo.kv_set(session, _rlike_day_key(rid), str(sent_today + 1))
    # значение — дата МСК (v1.3): уборка kv удаляет флаг через 30 дней
    from app.repo import _msk_date

    await repo.kv_set(session, once_key, _msk_date())


@router.callback_query(F.data.startswith("cv:"))
async def get_cv(cb: CallbackQuery, ctx: Ctx, session):
    cid = int(cb.data.split(":")[1])
    if not await _recruiter_guard(cb, ctx, session):
        return
    if not await _target_guard(cb, session, cid):
        return
    # v1.2: CV тратит очки дневного бюджета (SEARCH_CV_COST); повторная
    # выгрузка тому же рекрутеру в тот же день бесплатна
    if not await _charge_media(cb, ctx, session, "cv", cid,
                               ctx.cfg.search_cv_cost):
        return
    await cb.answer(texts.CV_SENT)
    cand = await repo.get_candidate(session, cid)
    await send_cv(ctx.bot, session, cb.from_user.id, cand)


@router.callback_query(F.data.startswith("vid:"))
async def get_video(cb: CallbackQuery, ctx: Ctx, session):
    """Видео из карточки кандидата (фото + видео не влезают в одно сообщение).

    v1.2: видео тоже тратит дневной бюджет (SEARCH_VIDEO_COST, дешевле CV).
    """
    cid = int(cb.data.split(":")[1])
    if not await _recruiter_guard(cb, ctx, session):
        return
    cand = await repo.get_candidate(session, cid)
    if cand is None or not cand.active or not cand.searchable \
            or not cand.video_file_id:
        await cb.answer(texts.CARD_UNAVAILABLE, show_alert=True)
        return
    if not await _charge_media(cb, ctx, session, "vid", cid,
                               ctx.cfg.search_video_cost):
        return
    await cb.answer()
    # v1.9 T3: видео кандидата — с запретом пересылки/сохранения
    await ctx.bot.send_video(cb.from_user.id, video=cand.video_file_id,
                             protect_content=True)


async def _charge_media(cb: CallbackQuery, ctx: Ctx, session, kind: str,
                        cid: int, cost: int) -> bool:
    """v1.2: списать очки за выгрузку CV/видео из дневного бюджета рекрутера.

    Правила: админ без списаний; за один и тот же файл тому же рекрутеру
    в тот же день очки не списываются (данные у него уже есть, а повторные
    клики не должны выжигать бюджет). Если очков не хватает — вежливый
    отказ с балансом, отправка не выполняется.
    """
    if ctx.cfg.is_admin(cb.from_user.id):
        return True
    if await repo.media_paid_today(session, kind, cb.from_user.id, cid):
        return True
    used = await repo.search_shown_today(session, cb.from_user.id)
    left = ctx.cfg.search_daily_limit - used
    if left < cost:
        await cb.answer(texts.MEDIA_LIMIT.format(need=cost, left=left),
                        show_alert=True)
        return False
    await repo.bump_search_counter(session, cb.from_user.id, cost)
    await repo.mark_media_paid(session, kind, cb.from_user.id, cid)
    await session.commit()
    return True


@router.callback_query(F.data.startswith("report:r:"))
async def repr_start(cb: CallbackQuery, ctx: Ctx, session):
    cid = int(cb.data.split(":")[2])
    if not await _recruiter_guard(cb, ctx, session):
        return
    if not await _target_guard(cb, session, cid):
        return
    await cb.answer()
    await cb.message.edit_reply_markup(reply_markup=report_reasons_kb("r", cid))


@router.callback_query(F.data.startswith("repr:"))
async def reprr_reason(cb: CallbackQuery, ctx: Ctx, session):
    _, cid_s, code = cb.data.split(":", 2)
    cid = int(cid_s)
    if not await _recruiter_guard(cb, ctx, session):
        return
    if not await _target_guard(cb, session, cid):
        return
    reason = REPORT_REASONS.get(code, code)
    rep = await repo.add_resume_report(session, cb.from_user.id, cid, reason)
    if rep is None:
        # с этого рекрутера на эту анкету уже есть нерешённый репорт
        await cb.answer(texts.REPORT_DUP, show_alert=True)
        return
    cand = await repo.get_candidate(session, cid)
    await cb.answer(texts.REPORT_THANKS)
    # алерт админу в предложку: id репорта + кнопки «скрыть/отклонить»
    try:
        await ctx.admin_bot.send_message(
            ctx.cfg.admin_chat_id,
            texts.ALERT_NEW_REPORT.format(
                rid=rep.id, reporter=f"@{cb.from_user.username or cb.from_user.id}",
                target="анкета кандидата",
                reason=html.quote(reason),
                card=f"<b>{html.quote(cand.display_name if cand else '')} — "
                     f"{html.quote(cand.title if cand else '')}</b>"),
            parse_mode="HTML",
            reply_markup=report_action_kb("r", rep.id))
    except Exception as e:  # noqa: BLE001
        log.warning("Алерт о репорте анкеты не ушёл: %s", e)


async def _edit_resume_kb(cb: CallbackQuery, ctx: Ctx, session, cid: int,
                          likes: int, liked: bool):
    cand = await repo.get_candidate(session, cid)
    if cand is None:
        return
    from app.distribution import ensure_blobs
    from app.keyboards import candidate_actions_kb
    await ensure_blobs(session, cand, "cv_blob")
    # B4: контакт — по актуальному username из Telegram (или tg://user?id)
    user = await repo.get_user(session, cid)
    contact_url = repo.candidate_contact_url(cand, user)
    has_cv = bool(cand.cv_blob or cand.cv_file_id)
    try:
        await cb.message.edit_reply_markup(reply_markup=candidate_actions_kb(
            cid, contact_url, likes, liked, has_cv,
            has_video=bool(cand.video_file_id)))
    except Exception:  # noqa: BLE001
        pass
