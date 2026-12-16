from datetime import datetime
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.inline_markup import TaskInlineKeyboardMarkup
from bot.menu import HOME, help_text, keyboard
from core.services.terms import accept_current_terms, get_current_terms
from core.services.users import delete_user, get_user, upsert_user

router = Router()
router.message.filter(F.chat.type == "private")


class AcceptTerms(CallbackData, prefix="accept_terms"):
    terms_id: int


@router.message(CommandStart())
async def start(
    message: Message,
    session_factory: async_sessionmaker[AsyncSession],
    state: FSMContext,
    command: CommandObject | None = None,
) -> None:  #!!!!!!
    telegram_user = message.from_user
    if telegram_user is None:
        return
    await state.set_state(None)
    await state.update_data(
        menu_section=HOME, menu_command=None, ai_input=None, start_assignment=None
    )

    async with session_factory.begin() as session:
        user = await upsert_user(
            session,
            telegram_id=telegram_user.id,
            first_name=telegram_user.first_name,
            username=telegram_user.username,
        )
        terms = await get_current_terms(session)

    payload = command.args if command else ""
    if payload and payload.startswith("assign_"):
        await state.update_data(start_assignment=payload)
    greeting = f"Привет, {user.first_name}! Я TaskBot — твой помощник по задачам."
    if terms is None:
        await message.answer(f"{greeting}\n\nСоглашение пока не опубликовано.")
        return

    if user.terms_version == terms.version and user.terms_accepted_at is not None:
        from bot.handlers.teams import open_assignment_link

        if payload and await open_assignment_link(
            message, state, session_factory, user.telegram_id, payload
        ):
            return
        await message.answer(
            f"{greeting}\n\nНапиши задачу одним сообщением. Обычный текст разбирает Google Gemini.",
            reply_markup=keyboard(),
        )
        return

    await message.answer(
        f"{greeting}\n\nОзнакомься с соглашением версии {terms.version} "
        "и политикой обработки персональных данных. Обычный текст в чате "
        "отправляется в Google Gemini для разбора задач.",
        reply_markup=TaskInlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Соглашение", url=terms.url_terms)],
                [
                    InlineKeyboardButton(
                        text="Политика обработки данных", url=terms.url_privacy
                    )
                ],
                [
                    InlineKeyboardButton(
                        text="Принимаю",
                        callback_data=AcceptTerms(terms_id=terms.id).pack(),
                    )
                ],
            ]
        ),
    )


@router.message(Command("help"))
async def show_help(message: Message) -> None:
    await message.answer(help_text())


@router.message(Command("settings"))
async def show_settings(
    message: Message, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    if message.from_user is None:
        return

    async with session_factory() as session:
        user = await get_user(session, message.from_user.id)

    if user is None:
        await message.answer("Профиль не найден. Отправь /start.")
        return

    morning = user.morning_report_time
    evening = user.evening_report_time
    morning_text = morning.strftime("%H:%M") if morning is not None else "не настроен"
    evening_text = evening.strftime("%H:%M") if evening is not None else "не настроен"
    await message.answer(
        "Настройки профиля\n\n"
        f"Часовой пояс: {user.timezone}\n"
        f"Утренний отчёт: {morning_text}\n"
        f"Вечерний отчёт: {evening_text}"
    )


@router.message(Command("timezone"))
async def set_timezone(
    message: Message,
    command: CommandObject,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    if message.from_user is None:
        return

    timezone = (command.args or "").strip()
    if not timezone:
        await message.answer("Укажи часовой пояс, например Europe/Moscow.")
        return

    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError):
        await message.answer("Часовой пояс не найден. Пример: Europe/Moscow.")
        return

    async with session_factory.begin() as session:
        user = await get_user(session, message.from_user.id)
        if user is not None:
            user.timezone = timezone

    if user is None:
        await message.answer("Профиль не найден. Отправь /start.")
        return

    await message.answer(f"Часовой пояс сохранён: {timezone}.")


@router.message(Command("morning", "evening"))
async def set_report_time(
    message: Message,
    command: CommandObject,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    if message.from_user is None:
        return

    raw_time = (command.args or "").strip()
    example = "Введи время в формате ЧЧ:ММ, например 09:00."
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", raw_time):
        await message.answer(example)
        return

    try:
        report_time = datetime.strptime(raw_time, "%H:%M").time()
    except ValueError:
        await message.answer(example)
        return

    async with session_factory.begin() as session:
        user = await get_user(session, message.from_user.id)
        if user is not None:
            if command.command == "morning":
                user.morning_report_time = report_time
            else:
                user.evening_report_time = report_time

    if user is None:
        await message.answer("Профиль не найден. Отправь /start.")
        return

    await message.answer(
        f"Время отчёта сохранено: {report_time:%H:%M} ({user.timezone})."
    )


@router.message(Command("terms"))
async def show_terms(
    message: Message, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session:
        terms = await get_current_terms(session)
    if terms is None:
        await message.answer("Соглашение пока не опубликовано.")
        return
    await message.answer(
        f"Действующее соглашение ({terms.version}):\n{terms.url_terms}\n\n"
        f"Политика обработки данных:\n{terms.url_privacy}\n\n"
        "Чтобы принять документы, отправь /start."
    )


@router.message(Command("consent"))
async def show_consent(
    message: Message, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    if message.from_user is None:
        return
    async with session_factory() as session:
        user = await get_user(session, message.from_user.id)
    if user is None or user.terms_version is None or user.terms_accepted_at is None:
        await message.answer("Согласие ещё не записано. Отправь /start.")
        return
    accepted_at = user.terms_accepted_at.astimezone(ZoneInfo(user.timezone))
    await message.answer(
        f"Принятая версия: {user.terms_version}\nДата согласия: {accepted_at:%d.%m.%Y %H:%M %Z}"
    )


@router.message(Command("delete_me"))
async def confirm_delete(message: Message) -> None:
    await message.answer(
        "Удалить профиль, согласие, задачи, созданные тобой команды и связанные поручения?",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="Удалить мои данные", callback_data="delete_profile"
                    ),
                    InlineKeyboardButton(text="Отмена", callback_data="keep_profile"),
                ]
            ]
        ),
    )


@router.callback_query(
    F.data.in_({"delete_profile", "keep_profile"}), F.message.chat.type == "private"
)
async def handle_delete(
    callback: CallbackQuery,
    session_factory: async_sessionmaker[AsyncSession],
    state: FSMContext,
) -> None:
    if callback.data == "delete_profile":
        async with session_factory.begin() as session:
            await delete_user(session, callback.from_user.id)
        await state.clear()
        reply = "Профиль и задачи удалены. Для новой регистрации отправь /start."
    else:
        reply = "Удаление отменено."
    await callback.answer()
    if isinstance(callback.message, Message):
        if callback.id.startswith("reply_"):
            await callback.message.answer(reply, reply_markup=keyboard())
        else:
            await callback.message.edit_text(reply)


@router.callback_query(AcceptTerms.filter(), F.message.chat.type == "private")
async def accept_terms(
    callback: CallbackQuery,
    callback_data: AcceptTerms,
    session_factory: async_sessionmaker[AsyncSession],
    state: FSMContext,
) -> None:
    async with session_factory.begin() as session:
        accepted = await accept_current_terms(
            session,
            telegram_id=callback.from_user.id,
            terms_id=callback_data.terms_id,
        )
        if accepted:
            from sqlalchemy import update, func
            from core.models import Notification

            await session.execute(
                update(Notification)
                .where(
                    Notification.user_id == callback.from_user.id,
                    Notification.delivered_at.is_(None),
                )
                .values(next_attempt_at=func.now())
            )

    if accepted:
        await state.set_state(None)
        await state.update_data(menu_section=HOME, menu_command=None, ai_input=None)
        await callback.answer("Согласие сохранено.")
        if isinstance(callback.message, Message):
            from bot.handlers.teams import open_assignment_link

            payload = (await state.get_data()).get("start_assignment")
            if payload and await open_assignment_link(
                callback.message, state, session_factory, callback.from_user.id, payload
            ):
                return
            await callback.message.answer(
                "Напиши задачу или выбери действие в меню.", reply_markup=keyboard()
            )
    else:
        await callback.answer(
            "Отправь /start, чтобы открыть действующую версию.", show_alert=True
        )


@router.message(Command("export_consent"))
async def export_consent(message: Message, session_factory):
    import json
    from aiogram.types import BufferedInputFile
    from sqlalchemy import select
    from core.models import TermsVersion

    async with session_factory() as session:
        user = await get_user(session, message.from_user.id)
        if user is None or user.terms_accepted_at is None:
            await message.answer("Согласие ещё не записано. Открой /start.")
            return
        terms = await session.scalar(
            select(TermsVersion).where(TermsVersion.version == user.terms_version)
        )
        payload = {
            "telegram_id": user.telegram_id,
            "version": user.terms_version,
            "accepted_at": user.terms_accepted_at.isoformat(),
            "url_terms": terms.url_terms if terms else None,
            "url_privacy": terms.url_privacy if terms else None,
        }
    document = BufferedInputFile(
        json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"),
        filename="consent.json",
    )
    await message.answer_document(document, caption="Сведения о твоём согласии.")
