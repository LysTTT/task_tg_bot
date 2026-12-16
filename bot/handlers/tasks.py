from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from bot.inline_markup import TaskInlineKeyboardMarkup
from core.services.task_labels import button_title, ensure_labels
from core.models import Recurrence, Task, TaskComment, TaskStatus
from core.services.tasks import (
    change_status,
    get_task,
    get_task_by_number,
    postpone_task,
    set_recurrence,
    add_comment,
)
from core.services.users import get_user

router = Router()
router.message.filter(F.chat.type == "private", F.from_user)
router.callback_query.filter(F.message.chat.type == "private")

STATUSES = {
    TaskStatus.NEW: "Новая",
    TaskStatus.IN_PROGRESS: "В работе",
    TaskStatus.COMPLETED: "Выполнена",
    TaskStatus.OVERDUE: "Просрочена",
    TaskStatus.POSTPONED: "Отложена",
    TaskStatus.CANCELLED: "Отменена",
}
USER_STATUSES = (
    TaskStatus.NEW,
    TaskStatus.IN_PROGRESS,
    TaskStatus.COMPLETED,
    TaskStatus.POSTPONED,
    TaskStatus.CANCELLED,
)
ACTIVE = (
    TaskStatus.NEW,
    TaskStatus.IN_PROGRESS,
    TaskStatus.POSTPONED,
    TaskStatus.OVERDUE,
)
LISTS = ("today", "tomorrow", "week", "overdue", "completed", "all")
PAGE_SIZE = 8
RECURRENCES = {
    Recurrence.DAILY: "Каждый день",
    Recurrence.WEEKLY: "Каждую неделю",
    Recurrence.MONTHLY: "Каждый месяц",
}


class TaskAction(CallbackData, prefix="task"):
    task_id: int
    status: TaskStatus


class TaskNavigation(CallbackData, prefix="task_nav"):
    action: str
    number: int


class PostponeTask(CallbackData, prefix="postpone"):
    task_id: int
    deadline: int
    period: str


class CommentAction(CallbackData, prefix="comment"):
    task_id: int
    action: str
    page: int = 1


class RecurrenceAction(CallbackData, prefix="repeat"):
    task_id: int
    rule: str


def card(task: Task, zone: ZoneInfo) -> str:
    deadline = (
        task.due_at.astimezone(zone).strftime("%d.%m.%Y %H:%M")
        if task.due_at
        else "без срока"
    )
    repeat = f"\nПовтор: {RECURRENCES[task.recurrence]}" if task.recurrence else ""
    if task.recurrence == Recurrence.MONTHLY:
        repeat += f" ({task.recurrence_day}-го числа)"
    return f"Задача №{task.number}\n{task.title}\nСтатус: {STATUSES[task.status]}\nСрок: {deadline}{repeat}"


def keyboard(task: Task) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=STATUSES[status],
                callback_data=TaskAction(task_id=task.id, status=status).pack(),
            )
        ]
        for status in USER_STATUSES
        if status != task.status
    ]
    if task.status in ACTIVE:
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=PostponeTask(
                        task_id=task.id,
                        deadline=int(task.due_at.timestamp()) if task.due_at else 0,
                        period=period,
                    ).pack(),
                )
                for label, period in (("На час", "hour"), ("На день", "day"))
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="Повторение",
                    callback_data=RecurrenceAction(
                        task_id=task.id, rule="choose"
                    ).pack(),
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="Написать комментарий",
                callback_data=CommentAction(task_id=task.id, action="add").pack(),
            ),
            InlineKeyboardButton(
                text="Комментарии",
                callback_data=CommentAction(task_id=task.id, action="view").pack(),
            ),
        ]
    )
    return TaskInlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(RecurrenceAction.filter())
async def configure_recurrence(
    callback: CallbackQuery,
    callback_data: RecurrenceAction,
    session_factory: async_sessionmaker[AsyncSession],
):
    if (
        callback_data.rule not in ("choose", "off", *RECURRENCES)
        or not 0 < callback_data.task_id < 2**63
    ):
        await callback.answer("Действие недоступно.", show_alert=True)
        return
    try:
        async with session_factory.begin() as session:
            task = await get_task(
                session,
                user_id=callback.from_user.id,
                task_id=callback_data.task_id,
                lock=True,
            )
            user = await get_user(session, callback.from_user.id)
            if task is None or user is None or task.status not in ACTIVE:
                await callback.answer("Активная задача не найдена.", show_alert=True)
                return
            if callback_data.rule != "choose":
                rule = (
                    None
                    if callback_data.rule == "off"
                    else Recurrence(callback_data.rule)
                )
                task = await set_recurrence(
                    session, user_id=user.telegram_id, task_id=task.id, rule=rule
                )
    except ValueError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await callback.answer()
    if not isinstance(callback.message, Message):
        return
    if callback_data.rule == "choose":
        rows = [
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=RecurrenceAction(
                        task_id=task.id,
                        rule=rule,
                    ).pack(),
                )
            ]
            for rule, label in (*RECURRENCES.items(), ("off", "Отключить повторение"))
        ]
        rows.append(
            [
                InlineKeyboardButton(
                    text="Назад к задаче",
                    callback_data=TaskNavigation(
                        action="task",
                        number=task.id,
                    ).pack(),
                )
            ]
        )
        await callback.message.edit_reply_markup(
            reply_markup=TaskInlineKeyboardMarkup(inline_keyboard=rows)
        )
    else:
        await callback.message.edit_text(
            card(task, ZoneInfo(user.timezone)), reply_markup=keyboard(task)
        )


@router.callback_query(PostponeTask.filter())
async def postpone(
    callback: CallbackQuery,
    callback_data: PostponeTask,
    session_factory: async_sessionmaker[AsyncSession],
):
    if (
        callback_data.period not in ("hour", "day")
        or not 0 < callback_data.task_id < 2**63
    ):
        await callback.answer("Действие недоступно.", show_alert=True)
        return
    async with session_factory.begin() as session:
        user = await get_user(session, callback.from_user.id)
        if user is None:
            await callback.answer("Открой бота заново через /start.", show_alert=True)
            return
        zone = ZoneInfo(user.timezone)
        now = datetime.now(UTC)
        # Для просроченной задачи отсчитываем перенос от текущего времени.
        try:
            base = max(now.timestamp(), callback_data.deadline)
            if callback_data.period == "day":
                local = datetime.fromtimestamp(base, zone)
                due_at = (local + timedelta(days=1)).astimezone(UTC)
            else:
                due_at = datetime.fromtimestamp(base, UTC) + timedelta(hours=1)
        except (ValueError, OverflowError, OSError):
            await callback.answer("Этот срок нельзя перенести.", show_alert=True)
            return
        task = await postpone_task(
            session,
            user_id=user.telegram_id,
            task_id=callback_data.task_id,
            expected_deadline=callback_data.deadline,
            due_at=due_at,
        )
    if task is None:
        await callback.answer(
            "Карточка устарела или задача закрыта. Открой её заново.", show_alert=True
        )
        return
    await callback.answer("Срок перенесён.")
    if isinstance(callback.message, Message):
        await callback.message.edit_text(card(task, zone), reply_markup=keyboard(task))


@router.message(Command("task"))
async def show_task(
    message: Message,
    command: CommandObject,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: int | None = None,
    internal_id: bool = False,
):
    if not (command.args or "").strip():
        from bot.handlers.task_picker import open_task_picker

        await open_task_picker(
            message,
            session_factory,
            message.from_user.id if user_id is None else user_id,
            "card",
        )
        return
    try:
        task_id = int(command.args or "")
        if not 0 < task_id < 2**63:
            raise ValueError
    except ValueError:
        await message.answer("Укажи номер задачи, например 12.")
        return
    owner_id = message.from_user.id if user_id is None else user_id
    async with session_factory() as session:
        user = await get_user(session, owner_id)
        if internal_id:
            task = await get_task(session, user_id=owner_id, task_id=task_id)
        else:
            task = await get_task_by_number(session, user_id=owner_id, number=task_id)
    if task is None or user is None:
        await message.answer("Задача не найдена.")
        return
    await message.answer(
        card(task, ZoneInfo(user.timezone)), reply_markup=keyboard(task)
    )


@router.message(Command("deadline"))
async def set_deadline(
    message: Message,
    command: CommandObject,
    session_factory: async_sessionmaker[AsyncSession],
):
    if not (command.args or "").strip():
        from bot.handlers.task_picker import open_task_picker

        await open_task_picker(
            message, session_factory, message.from_user.id, "deadline"
        )
        return
    try:
        raw_id, raw_time = (command.args or "").split(maxsplit=1)
        task_id = int(raw_id)
        if not 0 < task_id < 2**63:
            raise ValueError
        local_time = (
            None
            if raw_time in ("off", "без срока")
            else datetime.strptime(raw_time, "%Y-%m-%d %H:%M")
        )
    except ValueError:
        await message.answer(
            "Укажи номер, дату и время. Пример: 12 2026-12-18 18:00. Убрать срок: 12 без срока."
        )
        return
    async with session_factory.begin() as session:
        user = await get_user(session, message.from_user.id)
        task = await get_task_by_number(
            session, user_id=message.from_user.id, number=task_id, lock=True
        )
        if task is not None and user is not None:
            zone = ZoneInfo(user.timezone)
            if local_time is None:
                await set_recurrence(
                    session, user_id=user.telegram_id, task_id=task.id, rule=None
                )
            task.due_at = (
                local_time.replace(tzinfo=zone).astimezone(UTC) if local_time else None
            )
            if task.status == TaskStatus.OVERDUE:
                await change_status(
                    session,
                    user_id=user.telegram_id,
                    task_id=task.id,
                    status=TaskStatus.NEW,
                )
    if task is None or user is None:
        await message.answer("Задача не найдена.")
        return
    await message.answer(card(task, zone), reply_markup=keyboard(task))


@router.message(Command(*LISTS))
async def list_tasks(
    message: Message,
    command: CommandObject,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    user_id: int | None = None,
    settings=None,
):
    mode = command.command
    args = (command.args or "").strip()
    try:
        page = int(args or "1")
        if not 1 <= page <= 1_000_000:
            raise ValueError
    except ValueError:
        await message.answer(f"Укажи номер страницы. Пример: /{mode} 2")
        return

    owner_id = message.from_user.id if user_id is None else user_id
    async with session_factory() as session:
        user = await get_user(session, owner_id)
        if user is None:
            return
        zone = ZoneInfo(user.timezone)
        now = datetime.now(UTC)
        query = select(Task).where(Task.user_id == user.telegram_id)
        if mode in ("today", "tomorrow", "week"):
            day = now.astimezone(zone).date() + timedelta(days=int(mode == "tomorrow"))
            start = datetime.combine(day, time.min, zone)
            end = datetime.combine(
                day + timedelta(days=7 if mode == "week" else 1), time.min, zone
            )
            query = query.where(Task.due_at >= start, Task.due_at < end)
        elif mode == "overdue":
            query = query.where(Task.due_at < now, Task.status.in_(ACTIVE))
        elif mode == "completed":
            query = query.where(Task.status == TaskStatus.COMPLETED)
        tasks = (
            await session.scalars(
                query.order_by(Task.id.desc())
                .offset((page - 1) * PAGE_SIZE)
                .limit(PAGE_SIZE + 1)
            )
        ).all()
    if not tasks:
        await message.answer("Задач не найдено.")
        return
    await ensure_labels(settings, session_factory, owner_id, list(tasks[:PAGE_SIZE]))
    lines = [
        f"№{task.number} — {' '.join(task.title.split())[:160]} ({STATUSES[task.status]})"
        for task in tasks[:PAGE_SIZE]
    ]
    rows = [
        [
            InlineKeyboardButton(
                text=button_title(task),
                callback_data=TaskNavigation(action="task", number=task.id).pack(),
            )
        ]
        for task in tasks[:PAGE_SIZE]
    ]
    pages = [
        InlineKeyboardButton(
            text=label,
            callback_data=TaskNavigation(action=mode, number=number).pack(),
        )
        for label, number, enabled in (
            ("Назад", page - 1, page > 1),
            ("Дальше", page + 1, len(tasks) > PAGE_SIZE and page < 1_000_000),
        )
        if enabled
    ]
    if pages:
        rows.append(pages)
    await message.answer(
        "\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )


@router.callback_query(TaskNavigation.filter())
async def navigate_tasks(
    callback: CallbackQuery,
    callback_data: TaskNavigation,
    session_factory: async_sessionmaker[AsyncSession],
    settings=None,
):
    action = callback_data.action
    if not isinstance(callback.message, Message) or action not in ("task", *LISTS):
        await callback.answer("Действие недоступно.", show_alert=True)
        return
    await callback.answer()
    handler = show_task if action == "task" else list_tasks
    await handler(
        callback.message,
        CommandObject(command=action, args=str(callback_data.number)),
        session_factory,
        user_id=callback.from_user.id,
        **({"settings": settings} if action != "task" else {"internal_id": True}),
    )


@router.callback_query(TaskAction.filter())
async def update_task(
    callback: CallbackQuery,
    callback_data: TaskAction,
    session_factory: async_sessionmaker[AsyncSession],
):
    if (
        callback_data.status not in USER_STATUSES
        or not 0 < callback_data.task_id < 2**63
    ):
        await callback.answer("Это действие недоступно.", show_alert=True)
        return
    async with session_factory.begin() as session:
        task = await change_status(
            session,
            user_id=callback.from_user.id,
            task_id=callback_data.task_id,
            status=callback_data.status,
        )
        user = await get_user(session, callback.from_user.id)
        following = None
        if task is not None and task.recurrence and task.status == TaskStatus.COMPLETED:
            following = await session.scalar(
                select(Task).where(
                    Task.user_id == callback.from_user.id,
                    Task.creation_key == f"recurrence:{task.id}",
                )
            )
    if task is None or user is None:
        await callback.answer("Задача не найдена.", show_alert=True)
        return
    await callback.answer("Статус сохранён.")
    if isinstance(callback.message, Message):
        new_text = card(task, ZoneInfo(user.timezone))
        markup = keyboard(task)
        if following is not None:
            markup.inline_keyboard.append(
                [
                    InlineKeyboardButton(
                        text=button_title(following),
                        callback_data=TaskNavigation(
                            action="task", number=following.id
                        ).pack(),
                    )
                ]
            )
        if callback.message.text != new_text:
            await callback.message.edit_text(new_text, reply_markup=markup)


@router.message(F.document | F.photo | F.video | F.animation | F.audio | F.video_note)
async def unsupported_attachment(message: Message):
    await message.answer("Опиши задачу текстом или отправь голосовое сообщение.")


@router.callback_query(CommentAction.filter())
async def task_comments(
    callback: CallbackQuery,
    callback_data: CommentAction,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
):
    if (
        callback_data.action not in ("add", "view")
        or not 0 < callback_data.task_id < 2**63
        or not 1 <= callback_data.page <= 1_000_000
    ):
        await callback.answer("Действие недоступно.", show_alert=True)
        return
    if not isinstance(callback.message, Message):
        await callback.answer("Открой карточку задачи заново.", show_alert=True)
        return
    async with session_factory() as session:
        task = await get_task(
            session, user_id=callback.from_user.id, task_id=callback_data.task_id
        )
        user = await get_user(session, callback.from_user.id)
        if task is None or user is None:
            await callback.answer("Задача не найдена.", show_alert=True)
            return
        comments = (
            await session.scalars(
                select(TaskComment)
                .where(
                    TaskComment.task_id == task.id,
                )
                .order_by(TaskComment.id.desc())
                .offset((callback_data.page - 1) * 2)
                .limit(3)
            )
        ).all()
    await callback.answer()
    if callback_data.action == "add":
        from bot.menu import keyboard as menu_keyboard

        await state.update_data(comment_task=task.id, ai_input=None)
        await state.set_state("task:comment")
        await callback.message.answer(
            "Напиши комментарий до 1000 символов или нажми «Отмена ввода».",
            reply_markup=menu_keyboard("Задачи"),
        )
        return
    lines = [f"Комментарии к задаче №{task.number}"]
    zone = ZoneInfo(user.timezone)
    for comment in comments[:2]:
        lines.append(
            f"{comment.created_at.astimezone(zone):%d.%m.%Y %H:%M}\n{comment.body}"
        )
    if not comments:
        lines.append("Комментариев пока нет.")
    rows = []
    for label, page, enabled in (
        (
            "Ранее",
            callback_data.page + 1,
            len(comments) > 2 and callback_data.page < 1_000_000,
        ),
        ("Новее", callback_data.page - 1, callback_data.page > 1),
    ):
        if enabled:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=label,
                        callback_data=CommentAction(
                            task_id=task.id,
                            action="view",
                            page=page,
                        ).pack(),
                    )
                ]
            )
    rows.append(
        [
            InlineKeyboardButton(
                text="Открыть задачу",
                callback_data=TaskNavigation(
                    action="task",
                    number=task.id,
                ).pack(),
            )
        ]
    )
    await callback.message.answer(
        "\n\n".join(lines), reply_markup=TaskInlineKeyboardMarkup(inline_keyboard=rows)
    )


@router.message(StateFilter("task:comment"), F.text, ~F.text.startswith("/"))
async def save_comment(
    message: Message,
    state: FSMContext,
    session_factory: async_sessionmaker[AsyncSession],
):
    task_id = (await state.get_data()).get("comment_task")
    if task_id is None:
        await state.set_state(None)
        await message.answer(
            "Время ввода истекло. Открой задачу и нажми «Написать комментарий» ещё раз."
        )
        return
    try:
        async with session_factory.begin() as session:
            comment = await add_comment(
                session,
                user_id=message.from_user.id,
                task_id=task_id,
                body=message.text,
                message_id=message.message_id,
            )
    except ValueError as error:
        await message.answer(str(error))
        return
    await state.set_state(None)
    await state.update_data(comment_task=None)
    text = "Комментарий сохранён." if comment is not None else "Задача не найдена."
    await message.answer(text)
