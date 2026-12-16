from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import Recurrence, Task, TaskComment, TaskEvent, TaskStatus, User
from core.services.recurrence import next_occurrence


async def create_task(
    session: AsyncSession, *, user_id: int, title: str,
    short_title: str | None = None,
    due_at: datetime | None = None, creation_key: str | None = None,
    recurrence: Recurrence | None = None, recurrence_day: int | None = None,
    recurrence_time: time | None = None,
) -> Task:
    title = title.strip()
    if not title:
        raise ValueError("Название задачи не должно быть пустым.")

    if recurrence is not None:
        if due_at is None or due_at.tzinfo is None:
            raise ValueError("Для повторяющейся задачи нужен срок с часовым поясом.")
        user = await session.get(User, user_id)
        if user is None:
            raise ValueError("Профиль не найден.")
        local = due_at.astimezone(ZoneInfo(user.timezone))
        recurrence_day = recurrence_day or local.day
        recurrence_time = recurrence_time or local.time()
    if creation_key is not None:
        # Serialize retries before allocating a number, including concurrent saves.
        await session.scalar(
            select(User.telegram_id).where(User.telegram_id == user_id).with_for_update(key_share=True)
        )
        existing = await session.scalar(select(Task).where(
            Task.user_id == user_id, Task.creation_key == creation_key,
        ))
        if existing is not None:
            return existing
    statement = insert(Task).values(
        user_id=user_id, title=title, short_title=short_title, status=TaskStatus.NEW,
        due_at=due_at, creation_key=creation_key, recurrence=recurrence,
        recurrence_day=recurrence_day, recurrence_time=recurrence_time,
    ).on_conflict_do_nothing(constraint="uq_tasks_user_creation_key").returning(Task)
    task = await session.scalar(statement)
    if task is None:
        return (await session.scalars(select(Task).where(
            Task.user_id == user_id, Task.creation_key == creation_key,
        ))).one()
    session.add(TaskEvent(task_id=task.id, old_status=None, new_status=task.status))
    return task


async def get_task(
    session: AsyncSession, *, user_id: int, task_id: int, lock: bool = False
) -> Task | None:
    query = select(Task).where(Task.id == task_id, Task.user_id == user_id)
    return await session.scalar(query.with_for_update() if lock else query)


async def get_task_by_number(
    session: AsyncSession, *, user_id: int, number: int, lock: bool = False
) -> Task | None:
    query = select(Task).where(Task.user_id == user_id, Task.number == number)
    return await session.scalar(query.with_for_update() if lock else query)


async def change_status(
    session: AsyncSession, *, user_id: int, task_id: int, status: TaskStatus
) -> Task | None:
    task = await get_task(session, user_id=user_id, task_id=task_id, lock=True)
    if task is not None and task.status != status:
        session.add(TaskEvent(task_id=task.id, old_status=task.status, new_status=status))
        task.status = status
        if status == TaskStatus.COMPLETED and task.recurrence is not None:
            user = await session.get(User, user_id)
            due_at = next_occurrence(
                task.due_at, task.recurrence, ZoneInfo(user.timezone),
                month_day=task.recurrence_day, local_time=task.recurrence_time,
                now=datetime.now(UTC),
            )
            await create_task(
                session, user_id=user_id, title=task.title, short_title=task.short_title, due_at=due_at,
                creation_key=f"recurrence:{task.id}", recurrence=task.recurrence,
                recurrence_day=task.recurrence_day, recurrence_time=task.recurrence_time,
            )
    return task


async def postpone_task(
    session: AsyncSession, *, user_id: int, task_id: int,
    expected_deadline: int, due_at: datetime,
) -> Task | None:
    task = await get_task(session, user_id=user_id, task_id=task_id, lock=True)
    if task is None or task.status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED):
        return None
    current = int(task.due_at.timestamp()) if task.due_at else 0
    if current != expected_deadline:
        return None
    task.due_at = due_at
    await change_status(session, user_id=user_id, task_id=task_id, status=TaskStatus.POSTPONED)
    return task


async def set_recurrence(
    session: AsyncSession, *, user_id: int, task_id: int, rule: Recurrence | None,
) -> Task | None:
    task = await get_task(session, user_id=user_id, task_id=task_id, lock=True)
    if task is None or (rule is not None and task.status in (TaskStatus.COMPLETED, TaskStatus.CANCELLED)):
        return None
    if rule is not None and task.due_at is None:
        raise ValueError("Сначала задай срок задачи через кнопку «Изменить срок».")
    task.recurrence = rule
    if rule is not None:
        user = await session.get(User, user_id)
        local = task.due_at.astimezone(ZoneInfo(user.timezone))
        task.recurrence_day = local.day
        task.recurrence_time = local.time()
    else:
        task.recurrence_day = None
        task.recurrence_time = None
    return task


async def add_comment(
    session: AsyncSession, *, user_id: int, task_id: int,
    body: str, message_id: int | None = None,
) -> TaskComment | None:
    body = body.strip()
    if not 1 <= len(body) <= 1000:
        raise ValueError("Комментарий должен содержать от 1 до 1000 символов.")
    task = await get_task(session, user_id=user_id, task_id=task_id, lock=True)
    if task is None:
        return None
    comment = await session.scalar(insert(TaskComment).values(
        task_id=task_id, body=body, message_id=message_id,
    ).on_conflict_do_nothing(constraint="uq_task_comments_message").returning(TaskComment))
    if comment is None:
        return (await session.scalars(select(TaskComment).where(
            TaskComment.task_id == task_id, TaskComment.message_id == message_id,
        ))).one()
    return comment
