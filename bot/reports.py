import logging
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from sqlalchemy import delete, select, func
from aiohttp import ClientError
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy.dialects.postgresql import insert

from bot.handlers.tasks import ACTIVE, card, keyboard, TaskNavigation
from bot.messages import telegram_text
from core.services.admin import settings_values
from core.services.teams import CLOSED
from bot.notifications import send_notifications
from core.models import (
    Assignment,
    Delivery,
    Notification,
    Task,
    TaskEvent,
    TaskStatus,
    TermsVersion,
    User,
)
from core.services.terms import has_current_consent

logger = logging.getLogger(__name__)


async def deliver(
    bot: Bot, sessions, user_id: int, key: str, now: datetime, message: str, markup=None
):
    async with sessions.begin() as session:
        if not await has_current_consent(session, user_id):
            return
        claimed = await session.scalar(
            insert(Delivery)
            .values(user_id=user_id, key=key, expires_at=now + timedelta(days=2))
            .on_conflict_do_nothing()
            .returning(Delivery.key)
        )
        if claimed is not None:
            await bot.send_message(user_id, message, reply_markup=markup)


async def tick(bot: Bot, sessions) -> None:
    now = datetime.now(UTC)
    async with sessions.begin() as session:
        from core.services.llm_requests import purge_old_requests
        await purge_old_requests(session)
        config = await settings_values(session)
        grace = timedelta(minutes=config["delivery_grace_minutes"])
        offsets = config["reminder_offsets"]
        overdue = (
            await session.scalars(
                select(Task)
                .where(
                    Task.status.in_(
                        (TaskStatus.NEW, TaskStatus.IN_PROGRESS, TaskStatus.POSTPONED)
                    ),
                    Task.due_at <= now,
                )
                .limit(500)
                .with_for_update(skip_locked=True)
            )
        ).all()
        for task in overdue:
            session.add(
                TaskEvent(
                    task_id=task.id,
                    old_status=task.status,
                    new_status=TaskStatus.OVERDUE,
                )
            )
            task.status = TaskStatus.OVERDUE
        await session.execute(delete(Delivery).where(Delivery.expires_at < now))
        users = (
            await session.scalars(
                select(User)
                .join(TermsVersion, User.terms_version == TermsVersion.version)
                .where(
                    TermsVersion.is_current.is_(True),
                    User.terms_accepted_at.is_not(None),
                    ~User.is_blocked,
                )
            )
        ).all()
        reminders = (
            await session.scalars(
                select(Task).where(
                    Task.user_id.in_([user.telegram_id for user in users]),
                    Task.status.in_(ACTIVE),
                    Task.due_at > now - grace,
                    Task.due_at <= now + timedelta(minutes=max(offsets)),
                )
            )
        ).all()
        delegated = (
            await session.scalars(
                select(Assignment).where(
                    Assignment.due_at < now, ~Assignment.status.in_(CLOSED)
                )
            )
        ).all()
        eligible = {user.telegram_id for user in users}
        for item in delegated:
            for recipient in {item.issuer_id, item.assignee_id}:
                if recipient not in eligible:
                    continue
                claimed = await session.scalar(
                    insert(Delivery)
                    .values(
                        user_id=recipient,
                        key=f"assignment_overdue:{item.id}:{now.date()}",
                        expires_at=now + timedelta(days=2),
                    )
                    .on_conflict_do_nothing()
                    .returning(Delivery.key)
                )
                if claimed:
                    session.add(
                        Notification(
                            user_id=recipient,
                            assignment_id=item.id,
                            body=f"Просрочено поручение №{item.id}\n{item.title}",
                        )
                    )
    zones = {user.telegram_id: ZoneInfo(user.timezone) for user in users}
    for task in reminders:
        for minutes in offsets:
            scheduled = task.due_at - timedelta(minutes=minutes)
            if scheduled <= now < scheduled + grace:
                try:
                    await deliver(
                        bot,
                        sessions,
                        task.user_id,
                        f"reminder:{task.id}:{scheduled.isoformat()}:{minutes}",
                        now,
                        "Напоминание\n\n" + card(task, zones[task.user_id]),
                        keyboard(task),
                    )
                except (TelegramAPIError, ClientError, TimeoutError) as error:
                    logger.warning(
                        "Напоминание не отправлено: %s", type(error).__name__
                    )
    for user in users:
        local = now.astimezone(zones[user.telegram_id])
        for label, kind, report_time in (
            ("Утренний", "morning", user.morning_report_time),
            ("Вечерний", "evening", user.evening_report_time),
        ):
            if report_time is None:
                continue
            scheduled = datetime.combine(
                local.date(), report_time, local.tzinfo
            ).astimezone(UTC)
            if not scheduled <= now < scheduled + grace:
                continue
            start = datetime.combine(local.date(), time.min, local.tzinfo)
            end = datetime.combine(
                local.date() + timedelta(days=1), time.min, local.tzinfo
            )
            completed_today = (
                select(TaskEvent.id)
                .where(
                    TaskEvent.task_id == Task.id,
                    TaskEvent.new_status == TaskStatus.COMPLETED,
                    TaskEvent.created_at >= start,
                    TaskEvent.created_at < end,
                )
                .exists()
            )
            async with sessions() as session:
                completed = await session.scalar(
                    select(func.count())
                    .select_from(Task)
                    .where(
                        Task.user_id == user.telegram_id,
                        Task.status == TaskStatus.COMPLETED,
                        completed_today,
                    )
                )
                overdue_count = await session.scalar(
                    select(func.count())
                    .select_from(Task)
                    .where(
                        Task.user_id == user.telegram_id,
                        Task.status.in_(ACTIVE),
                        Task.due_at < now,
                    )
                )
                query = select(Task).where(Task.user_id == user.telegram_id)
                if kind == "morning":
                    query = query.where(
                        Task.due_at >= start, Task.due_at < end, Task.status.in_(ACTIVE)
                    )
                else:
                    query = query.where(
                        Task.status == TaskStatus.COMPLETED, completed_today
                    )
                tasks = list(
                    await session.scalars(query.order_by(Task.id.desc()).limit(8))
                )
            summary = (
                "\n".join(
                    f"№{task.id} — {' '.join(task.title.split())[:100]}"
                    for task in tasks
                )
                or "Нет задач."
            )
            body = telegram_text(
                config[f"report_template_{kind}"].format(
                    date=local.strftime("%d.%m.%Y"),
                    tasks=summary,
                    completed=completed,
                    overdue=overdue_count,
                )
            )
            rows = [
                [
                    InlineKeyboardButton(
                        text=f"Открыть №{task.id}",
                        callback_data=TaskNavigation(
                            action="task", number=task.id
                        ).pack(),
                    )
                ]
                for task in tasks
            ]
            try:
                await deliver(
                    bot,
                    sessions,
                    user.telegram_id,
                    f"report:{label}:{local.date()}",
                    now,
                    body,
                    InlineKeyboardMarkup(inline_keyboard=rows) if rows else None,
                )
            except (TelegramAPIError, ClientError, TimeoutError) as error:
                logger.warning("Отчёт не отправлен: %s", type(error).__name__)
    await send_notifications(bot, sessions)
