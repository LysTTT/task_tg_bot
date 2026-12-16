import asyncio
import logging
from datetime import UTC, datetime
from time import perf_counter, time
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiohttp import ClientError
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.inline_markup import TaskInlineKeyboardMarkup
from bot.menu import HOME, keyboard as menu_keyboard
from bot.handlers.tasks import RECURRENCES, card, keyboard
from core.config import BotSettings
from core.models import Recurrence
from core.services.gemini import TaskDraft, parse_task
from core.services.speech import VOICE_TIMEOUT, transcribe_voice
from core.services.tasks import create_task
from core.services.llm_requests import record_parse_result
from core.services.users import get_user

logger = logging.getLogger(__name__)
router = Router()
router.message.filter(F.chat.type == "private", F.from_user)
router.callback_query.filter(F.message.chat.type == "private")
VOICE_LIMIT = 5_000_000
DRAFT_LIFETIME = 900


def buttons(action: str, nonce: str, label: str) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(text=label, callback_data=f"{action}:{nonce}"),
            InlineKeyboardButton(text="Отмена", callback_data=f"discard_ai:{nonce}"),
        ]
    ]
    if action == "save_ai":
        rows.append(
            [InlineKeyboardButton(text="Изменить", callback_data=f"edit_ai:{nonce}")]
        )
    return TaskInlineKeyboardMarkup(inline_keyboard=rows)


async def pending(callback: CallbackQuery, state: FSMContext) -> dict | None:
    data = (await state.get_data()).get("ai_task", {})
    if callback.data.rpartition(":")[2] != data.get("nonce") or time() >= data.get(
        "expires", 0
    ):
        await callback.answer("Открой новый черновик.", show_alert=True)
        return None
    return data


async def prepare_draft(
    message: Message,
    settings: BotSettings,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: int,
    text: str,
    from_voice: bool = False,
) -> None:
    async with session_factory() as session:
        user = await get_user(session, user_id)
    if user is None:
        await message.answer("Отправь /start, чтобы создать профиль.")
        return
    zone = ZoneInfo(user.timezone)
    started = perf_counter()
    try:
        draft = await parse_task(settings, datetime.now(zone), user.timezone, text=text)
    except (
        ClientError,
        TimeoutError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ) as error:
        await record_parse_result(
            session_factory,
            settings,
            user_id=user_id,
            from_voice=from_voice,
            duration_ms=int((perf_counter() - started) * 1000),
            error_type=type(error).__name__,
            request_text=text,
            result_text=type(error).__name__,
        )
        nonce = uuid4().hex
        await state.update_data(
            ai_input=None,
            ai_task={
                "nonce": nonce,
                "expires": time() + DRAFT_LIFETIME,
                "text": text,
                "from_voice": from_voice,
            }
        )
        await message.answer(
            "Не удалось разобрать сообщение. Текст сохранён на 15 минут, попробуй ещё раз.",
            reply_markup=buttons("retry_ai", nonce, "Повторить разбор"),
        )
        return
    await record_parse_result(
        session_factory,
        settings,
        user_id=user_id,
        from_voice=from_voice,
        duration_ms=int((perf_counter() - started) * 1000),
        request_text=text,
        result_text=draft.model_dump_json(),
    )
    await state.update_data(ai_input=None, ai_task={})
    if draft.kind == "not_task":
        await message.answer(
            "Не нашёл задачи. Напиши, что нужно сделать. Например, «Купить хлеб»."
        )
        return
    if draft.kind == "unclear_deadline":
        await state.update_data(
            ai_input={"text": text, "expires": time() + DRAFT_LIFETIME}
        )
        await message.answer(
            "Когда нужно выполнить задачу? Напиши, например, «завтра в 18:00» или «без срока»."
        )
        return
    nonce = uuid4().hex
    await state.update_data(
        ai_task={
            "nonce": nonce,
            "expires": time() + DRAFT_LIFETIME,
            "draft": draft.model_dump_json(),
        }
    )
    deadline = (
        draft.due_at.astimezone(zone).strftime("%d.%m.%Y %H:%M")
        if draft.due_at
        else "без срока"
    )
    repeat = (
        f"\nПовтор: {RECURRENCES[Recurrence(draft.recurrence)]}"
        if draft.recurrence
        else ""
    )
    if draft.recurrence == "monthly":
        day = draft.recurrence_day or draft.due_at.astimezone(zone).day
        repeat += f" ({day}-го числа)"
    transcript = ""
    if from_voice:
        preview = text if len(text) <= 3000 else text[:3000] + "…"
        transcript = f"Распознано: {preview}\n\n"
    await message.answer(
        f"{transcript}Черновик\n{draft.title}\nСрок: {deadline}{repeat}\nПроверь данные и сохрани задачу.",
        reply_markup=buttons("save_ai", nonce, "Сохранить"),
    )


@router.message(Command("ai"))
@router.message(F.text, ~F.text.startswith("/"))
async def draft_text(
    message: Message,
    settings: BotSettings,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
    command: CommandObject | None = None,
) -> None:
    context = await state.get_data()
    if (
        command is None
        and context.get("menu_section", HOME) != HOME
        and not context.get("ai_input")
    ):
        await message.answer(
            "Чтобы добавить личную задачу, перейди в главное меню и напиши её текстом.",
            reply_markup=menu_keyboard(context.get("menu_section", HOME)),
        )
        return
    text = (command.args or "") if command is not None else message.text
    text = (text or "").strip()
    if not settings.gemini_api_key.get_secret_value():
        await message.answer(
            "Распознавание задач пока недоступно. Для него нужен ключ Gemini в настройках бота."
        )
    elif not text:
        await message.answer(
            "Напиши задачу одним сообщением. Например, «Купить хлеб 18 декабря в 6 вечера»."
        )
    else:
        previous = (await state.get_data()).get("ai_input")
        if previous and time() < previous["expires"]:
            text = (
                f"Исходная задача: {previous['text']}\nУточнение пользователя: {text}"
            )
        await prepare_draft(
            message,
            settings,
            state,
            session_factory,
            user_id=message.from_user.id,
            text=text,
        )


@router.message(F.voice)
async def offer_voice(
    message: Message, settings: BotSettings, state: FSMContext
) -> None:
    voice = message.voice
    if not settings.gemini_api_key.get_secret_value():
        await message.answer(
            "Распознавание задач пока недоступно. Для него нужен ключ Gemini в настройках бота."
        )
    elif voice.duration > 60 or not 0 < (voice.file_size or 0) <= VOICE_LIMIT:
        await message.answer("Отправь голосовое сообщение до минуты и до 5 МБ.")
    else:
        nonce = uuid4().hex
        await state.update_data(
            ai_input=None,
            ai_task={
                "nonce": nonce,
                "expires": time() + DRAFT_LIFETIME,
                "voice_id": voice.file_id,
            },
        )
        await message.answer(
            "Бот расшифрует запись локально и отправит полученный текст в Google Gemini.",
            reply_markup=buttons("send_voice_ai", nonce, "Распознать голосовое"),
        )


@router.callback_query(F.data.startswith("send_voice_ai:"))
async def draft_voice(
    callback: CallbackQuery,
    bot: Bot,
    settings: BotSettings,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    data = await pending(callback, state)
    if data is None:
        return
    if not isinstance(callback.message, Message) or not data.get("voice_id"):
        await callback.answer("Отправь голосовое сообщение заново.", show_alert=True)
        return
    await callback.answer("Распознаю голосовое.")
    await state.update_data(ai_task={})
    try:
        async with asyncio.timeout(VOICE_TIMEOUT):
            try:
                stream = await bot.download(data["voice_id"], timeout=10)
                voice = b""
                if stream is not None:
                    with stream:
                        voice = stream.read(VOICE_LIMIT + 1)
            except (TelegramAPIError, TimeoutError):
                voice = b""
            if not 0 < len(voice) <= VOICE_LIMIT:
                await callback.message.answer(
                    "Не удалось прочитать запись. Отправь её заново."
                )
                return
            text = await transcribe_voice(voice)
    except TimeoutError:
        await state.set_state(None)
        await state.update_data(ai_input=None, ai_task={})
        logger.warning("Распознавание голосового отменено по таймауту")

        await callback.message.answer(
            "Не удалось распознать голосовое за 2 минуты. Распознавание отменено. Можно отправить новое голосовое или написать задачу текстом.",
            reply_markup=menu_keyboard(),
        )
        return
    except Exception as error:
        logger.warning(
            "Ошибка расшифровки голосового: %s (%s)",
            type(error).__name__,
            str(error)[:100],
        )
        await callback.message.answer(
            "Не удалось расшифровать запись. Попробуй ещё раз или напиши задачу текстом."
        )
        return
    if not text:
        await callback.message.answer(
            "Не удалось разобрать речь. Запиши голосовое ещё раз или напиши задачу текстом."
        )
        return
    await prepare_draft(
        callback.message,
        settings,
        state,
        session_factory,
        user_id=callback.from_user.id,
        text=text,
        from_voice=True,
    )


@router.callback_query(F.data.startswith("retry_ai:"))
async def retry(
    callback: CallbackQuery,
    settings: BotSettings,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    data = await pending(callback, state)
    if data is None:
        return
    if not isinstance(callback.message, Message) or not data.get("text"):
        await callback.answer("Отправь задачу заново.", show_alert=True)
        return
    await callback.answer("Повторяю разбор.")
    await prepare_draft(
        callback.message,
        settings,
        state,
        session_factory,
        user_id=callback.from_user.id,
        text=data["text"],
        from_voice=data.get("from_voice", False),
    )


@router.callback_query(F.data.startswith("edit_ai:"))
async def edit(callback: CallbackQuery, state: FSMContext) -> None:
    data = await pending(callback, state)
    if data is None:
        return
    if not data.get("draft"):
        await callback.answer("Черновик ещё не готов.", show_alert=True)
        return
    draft = TaskDraft.model_validate_json(data["draft"])
    await state.update_data(
        ai_input={
            "text": f"{draft.title}. Срок: {draft.due_at.isoformat() if draft.due_at else 'без срока'}. Повтор: {draft.recurrence or 'нет'}. Число месяца: {draft.recurrence_day}",
            "expires": time() + DRAFT_LIFETIME,
        }
    )
    await callback.answer()
    if isinstance(callback.message, Message):
        await callback.message.answer(
            "Напиши, что изменить, например «перенеси на завтра в 18:00»."
        )


@router.callback_query(F.data.startswith("discard_ai:"))
async def discard(callback: CallbackQuery, state: FSMContext) -> None:
    if await pending(callback, state) is None:
        return
    await state.update_data(ai_task={}, ai_input=None)
    await callback.answer("Отменено.")
    if isinstance(callback.message, Message):
        if callback.id.startswith("reply_"):
            await callback.message.answer("Черновик отменён.", reply_markup=menu_keyboard())
        else:
            await callback.message.edit_reply_markup(reply_markup=None)


@router.callback_query(F.data.startswith("save_ai:"))
async def save(
    callback: CallbackQuery,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    data = await pending(callback, state)
    if data is None:
        return
    if not data.get("draft"):
        await callback.answer("Черновик ещё не готов.", show_alert=True)
        return
    draft = TaskDraft.model_validate_json(data["draft"])
    async with session_factory.begin() as session:
        user = await get_user(session, callback.from_user.id)
        if user is not None:
            task = await create_task(
                session,
                user_id=user.telegram_id,
                title=draft.title,
                short_title=draft.short_title or None,
                due_at=draft.due_at.astimezone(UTC) if draft.due_at else None,
                creation_key=data["nonce"],
                recurrence=Recurrence(draft.recurrence) if draft.recurrence else None,
                recurrence_day=draft.recurrence_day,
            )
    await state.update_data(ai_task={}, ai_input=None)
    if user is None:
        await callback.answer("Отправь /start, чтобы создать профиль.", show_alert=True)
        return
    await callback.answer("Задача сохранена.")
    if isinstance(callback.message, Message):
        await callback.message.edit_text(
            card(task, ZoneInfo(user.timezone)), reply_markup=keyboard(task)
        )
