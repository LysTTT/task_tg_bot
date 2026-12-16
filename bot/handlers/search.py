from datetime import UTC, datetime
from time import perf_counter, time
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiohttp import ClientError
from aiogram import F, Router
from aiogram.filters import Command, CommandObject
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.handlers.tasks import PAGE_SIZE, STATUSES, TaskNavigation
from bot.menu import keyboard
from core.config import BotSettings
from core.services.llm_requests import record_parse_result
from core.services.search import SearchFilters, find_tasks, parse_search
from core.services.users import get_user
from core.services.task_labels import button_title, ensure_labels

router = Router()
router.message.filter(F.chat.type == "private", F.from_user)
router.callback_query.filter(F.message.chat.type == "private")


class SearchPage(CallbackData, prefix="search_page"):
    nonce: str
    page: int


async def show_results(
    message: Message,
    session_factory,
    *,
    user_id: int,
    data: dict,
    page: int,
    settings=None,
) -> None:
    filters = SearchFilters.model_validate_json(data["filters"])
    async with session_factory() as session:
        user = await get_user(session, user_id)
        if user is None:
            await message.answer("Профиль не найден. Отправь /start.")
            return
        tasks = await find_tasks(
            session,
            user_id=user_id,
            filters=filters,
            now=datetime.fromisoformat(data["now"]),
            page=page,
            page_size=PAGE_SIZE,
        )
    await ensure_labels(settings, session_factory, user_id, list(tasks[:PAGE_SIZE]))
    zone = ZoneInfo(user.timezone)
    lines = ["Результаты поиска"]
    if filters.terms:
        lines.append("Слова в названии: " + ", ".join(filters.terms))
    if filters.statuses:
        lines.append(
            "Статусы: " + ", ".join(STATUSES[status] for status in filters.statuses)
        )
    if filters.due_from:
        lines.append(f"Срок от {filters.due_from.astimezone(zone):%d.%m.%Y %H:%M}")
    if filters.due_before:
        lines.append(
            f"Срок до {filters.due_before.astimezone(zone):%d.%m.%Y %H:%M}, не включая"
        )
    if filters.without_deadline:
        lines.append("Без срока")
    if filters.overdue:
        lines.append("Просроченные незавершённые задачи")
    lines.extend(
        f"№{task.number} — {' '.join(task.title.split())[:80]} ({STATUSES[task.status]})"
        for task in tasks[:PAGE_SIZE]
    )
    if not tasks:
        lines.append("Задач не найдено.")
    rows = [
        [
            InlineKeyboardButton(
                text=button_title(task),
                callback_data=TaskNavigation(
                    action="task",
                    number=task.id,
                ).pack(),
            )
        ]
        for task in tasks[:PAGE_SIZE]
    ]
    pages = []
    for label, number, enabled in (
        ("Назад", page - 1, page > 1),
        ("Дальше", page + 1, len(tasks) > PAGE_SIZE and page < 1_000_000),
    ):
        if enabled:
            pages.append(
                InlineKeyboardButton(
                    text=label,
                    callback_data=SearchPage(nonce=data["nonce"], page=number).pack(),
                )
            )
    if pages:
        rows.append(pages)
    await message.answer(
        "\n".join(lines),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
    )


async def ask_search(message: Message, state: FSMContext, prompt: str) -> None:
    await state.update_data(menu_command="search", menu_section="Задачи", ai_input=None)
    await state.set_state("menu:waiting")
    await message.answer(prompt, reply_markup=keyboard("Задачи"))


@router.message(Command("search"))
async def search_tasks(
    message: Message,
    command: CommandObject,
    settings: BotSettings,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    query = (command.args or "").strip()
    await state.update_data(ai_input=None)
    if not query:
        await ask_search(
            message,
            state,
            "Напиши запрос, например «покажи просроченные задачи про документы».",
        )
        return
    if not settings.gemini_api_key.get_secret_value():
        await message.answer(
            "Поиск на естественном языке пока недоступен: нужен ключ Gemini."
        )
        return
    async with session_factory() as session:
        user = await get_user(session, message.from_user.id)
    if user is None:
        await message.answer("Профиль не найден. Отправь /start.")
        return
    now = datetime.now(UTC)
    started = perf_counter()
    try:
        filters = await parse_search(
            settings, now.astimezone(ZoneInfo(user.timezone)), user.timezone, query
        )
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
            user_id=user.telegram_id,
            from_voice=False,
            duration_ms=int((perf_counter() - started) * 1000),
            error_type=type(error).__name__,
            request_text=query,
            result_text=type(error).__name__,
        )
        await ask_search(
            message,
            state,
            "Не удалось разобрать запрос. Отправь его ещё раз или нажми «Отмена ввода».",
        )
        return
    await record_parse_result(
        session_factory,
        settings,
        user_id=user.telegram_id,
        from_voice=False,
        duration_ms=int((perf_counter() - started) * 1000),
        request_text=query,
        result_text=filters.model_dump_json(),
    )
    if filters.kind == "unclear":
        await ask_search(
            message,
            state,
            "Уточни, какие задачи найти. Например, «невыполненные задачи на завтра».",
        )
        return
    await state.set_state(None)
    await state.update_data(menu_command=None)
    data = {
        "nonce": uuid4().hex,
        "expires": time() + 900,
        "now": now.isoformat(),
        "filters": filters.model_dump_json(),
    }
    await state.update_data(task_search=data)
    await show_results(
        message,
        session_factory,
        user_id=user.telegram_id,
        data=data,
        page=1,
        settings=settings,
    )


@router.callback_query(SearchPage.filter())
async def search_page(
    callback: CallbackQuery,
    callback_data: SearchPage,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
    settings=None,
) -> None:
    data = (await state.get_data()).get("task_search", {})
    if (
        callback_data.nonce != data.get("nonce")
        or time() >= data.get("expires", 0)
        or not 1 <= callback_data.page <= 1_000_000
        or not isinstance(callback.message, Message)
    ):
        await callback.answer("Поиск устарел. Выполни новый запрос.", show_alert=True)
        return
    await callback.answer()
    await show_results(
        callback.message,
        session_factory,
        user_id=callback.from_user.id,
        data=data,
        page=callback_data.page,
        settings=settings,
    )
