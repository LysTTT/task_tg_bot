from datetime import datetime, UTC
from zoneinfo import ZoneInfo
from aiogram import F, Router
from aiogram.filters import CommandObject, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiohttp import ClientError
from sqlalchemy import select
from core.models import Task, TaskStatus
from core.services.tasks import get_task, set_recurrence
from core.services.task_labels import ensure_labels
from core.services.gemini import parse_task
from core.services.llm_requests import record_parse_result
from bot.handlers.tasks import ACTIVE, show_task
from bot.menu import keyboard

router = Router()
router.callback_query.filter(F.message.chat.type == "private")
router.message.filter(F.chat.type == "private", F.from_user)


class TaskChoice(CallbackData, prefix="choose_task"):
    purpose: str
    task_id: int = 0
    page: int = 1


async def open_task_picker(message, sessions, user_id, purpose, page=1, settings=None):
    if purpose not in ("card", "deadline", "delegate") or not 1 <= page <= 1000000:
        raise ValueError("Недоступный список.")
    async with sessions() as session:
        items = list(
            await session.scalars(
                select(Task)
                .where(Task.user_id == user_id, Task.status.in_(ACTIVE))
                .order_by(Task.id.desc())
                .offset((page - 1) * 8)
                .limit(9)
            )
        )
    await ensure_labels(settings, sessions, user_id, items[:8])
    rows = [
        [
            InlineKeyboardButton(
                text=f"{(page-1)*8+index}. {task.short_title or ' '.join(task.title.split()[:2])}",
                callback_data=TaskChoice(purpose=purpose, task_id=task.id).pack(),
            )
        ]
        for index, task in enumerate(items[:8], 1)
    ]
    for label, number, enabled in (
        ("Назад", page - 1, page > 1),
        ("Дальше", page + 1, len(items) > 8),
    ):
        if enabled:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=label,
                        callback_data=TaskChoice(purpose=purpose, page=number).pack(),
                    )
                ]
            )
    await message.answer(
        "Выбери задачу." if items else "Действующих задач пока нет.",
        reply_markup=(
            InlineKeyboardMarkup(inline_keyboard=rows) if rows else keyboard("Задачи")
        ),
    )


@router.callback_query(TaskChoice.filter())
async def choose_task(
    callback: CallbackQuery,
    callback_data: TaskChoice,
    state: FSMContext,
    session_factory,
    settings,
):
    await callback.answer()
    data = callback_data
    if (
        data.purpose not in ("card", "deadline", "delegate")
        or not 0 <= data.task_id < 2**63
    ):
        return
    if not data.task_id:
        await open_task_picker(
            callback.message,
            session_factory,
            callback.from_user.id,
            data.purpose,
            data.page,
            settings,
        )
        return
    async with session_factory() as session:
        task = await get_task(
            session, user_id=callback.from_user.id, task_id=data.task_id
        )
    if task is None or task.status not in ACTIVE:
        await callback.message.answer("Задача больше не доступна. Выбери другую.")
        return
    await state.set_state(None)
    if data.purpose == "card":
        await show_task(
            callback.message,
            CommandObject(command="task", args=str(task.id)),
            session_factory,
            user_id=callback.from_user.id,
        )
    elif data.purpose == "delegate":
        from bot.handlers.teams import team_list

        await state.update_data(delegated_task=task.id)
        await team_list(
            callback.message, session_factory, callback.from_user.id, choose=True
        )
    else:
        await state.update_data(deadline_task=task.id)
        await state.set_state("task_picker:deadline")
        await callback.message.answer(
            f"Новый срок для «{task.title}»? Например, «завтра вечером» или «без срока».",
            reply_markup=keyboard("Задачи"),
        )


@router.message(StateFilter("task_picker:deadline"), F.text, ~F.text.startswith("/"))
async def deadline_value(
    message: Message, state: FSMContext, session_factory, settings
):
    data = await state.get_data()
    async with session_factory() as session:
        task = await get_task(
            session, user_id=message.from_user.id, task_id=data.get("deadline_task", 0)
        )
        from core.models import User

        user = await session.get(User, message.from_user.id)
    if task is None or task.status not in ACTIVE:
        await state.set_state(None)
        await message.answer("Задача больше не доступна.")
        return
    source = f"{task.title}. Новый срок: {message.text}"
    raw = None
    try:
        draft = await parse_task(
            settings, datetime.now(ZoneInfo(user.timezone)), user.timezone, text=source
        )
        raw = draft.model_dump_json()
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
            duration_ms=0,
            error_type=type(error).__name__,
            request_text=source,
            result_text=raw or type(error).__name__,
        )
        await message.answer("Не удалось разобрать срок. Повтори сообщение позже.")
        return
    await record_parse_result(
        session_factory,
        settings,
        user_id=user.telegram_id,
        from_voice=False,
        duration_ms=0,
        request_text=source,
        result_text=raw,
    )
    if draft.kind != "task":
        await message.answer(
            "Уточни срок, например «во вторник вечером» или «без срока»."
        )
        return
    async with session_factory.begin() as session:
        current = await get_task(
            session, user_id=user.telegram_id, task_id=task.id, lock=True
        )
        if current is None or current.status not in ACTIVE:
            await message.answer("Задача больше не доступна.")
            return
        current.due_at = draft.due_at
        if draft.due_at is None:
            await set_recurrence(
                session, user_id=user.telegram_id, task_id=task.id, rule=None
            )
        if current.status == TaskStatus.OVERDUE and (
            draft.due_at is None or draft.due_at > datetime.now(UTC)
        ):
            from core.services.tasks import change_status

            await change_status(
                session,
                user_id=user.telegram_id,
                task_id=task.id,
                status=TaskStatus.NEW,
            )
    await state.set_state(None)
    await show_task(
        message, CommandObject(command="task", args=str(task.id)), session_factory
    )
