import logging
from datetime import UTC, datetime, timedelta

from aiohttp import ClientError
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select

from core.models import Notification, Assignment, User
from bot.assignment_views import assignment_keyboard
from core.services.terms import has_current_consent

logger = logging.getLogger(__name__)


async def send_notifications(bot, sessions) -> None:
    now = datetime.now(UTC)
    async with sessions() as session:
        ids = list(
            await session.scalars(
                select(Notification.id)
                .join(User, User.telegram_id == Notification.user_id)
                .where(
                    ~User.is_blocked,
                    Notification.delivered_at.is_(None),
                    Notification.next_attempt_at <= now,
                )
                .order_by(Notification.id)
                .limit(50)
            )
        )
    for notification_id in ids:
        async with sessions.begin() as session:
            item = await session.scalar(
                select(Notification)
                .where(
                    Notification.id == notification_id,
                    Notification.delivered_at.is_(None),
                    Notification.next_attempt_at <= now,
                )
                .with_for_update(skip_locked=True)
            )
            if item is None:
                continue
            if not await has_current_consent(session, item.user_id, require_active=True):
                item.next_attempt_at = now + timedelta(hours=24)
                continue
            assignment = (
                await session.get(Assignment, item.assignment_id)
                if item.kind == "assignment"
                else None
            )
            item.attempts += 1
            try:
                await bot.send_message(
                    item.user_id,
                    item.body,
                    reply_markup=(
                        assignment_keyboard(assignment, item.user_id)
                        if assignment is not None
                        else InlineKeyboardMarkup(
                            inline_keyboard=[
                                [
                                    InlineKeyboardButton(
                                        text="Открыть поручение",
                                        callback_data=f"assignment:{item.assignment_id}:open:1",
                                    )
                                ]
                            ]
                        )
                    ),
                )
            except (TelegramAPIError, ClientError, TimeoutError) as error:
                item.error_type = type(error).__name__
                delay = min(3600, 30 * 2 ** min(item.attempts, 7))
                if isinstance(error, TelegramRetryAfter):
                    delay = max(delay, error.retry_after)
                if isinstance(error, TelegramForbiddenError):
                    delay = 86400
                item.next_attempt_at = now + timedelta(seconds=delay)
                logger.warning("Уведомление %s отложено: %s", item.id, item.error_type)
            else:
                item.delivered_at = now
                item.error_type = None


async def notification_worker(bot, sessions):
    import asyncio
    from core.services.llm_requests import purge_old_requests

    counter = 0
    while True:
        try:
            await send_notifications(bot, sessions)
            if counter % 3600 == 0:
                async with sessions.begin() as session:
                    await purge_old_requests(session)
        except Exception as error:
            logger.warning("Очередь уведомлений: %s", type(error).__name__)
        counter += 1
        await asyncio.sleep(1)
