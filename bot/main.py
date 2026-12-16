import asyncio
import logging
from contextlib import suppress

from aiogram import Bot
from sqlalchemy.ext.asyncio import async_sessionmaker

from bot.runtime import create_dispatcher
from core.config import BotSettings
from core.database import create_db_engine
from core.logging_config import clear_logs_monthly, setup_logging

logger = logging.getLogger(__name__)


async def main() -> None:
    log_file = setup_logging()
    settings = BotSettings()

    engine = create_db_engine(settings)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    bot = Bot(token=settings.bot_token.get_secret_value())
    dispatcher = create_dispatcher(settings, session_factory)
    from bot.reply_navigation import ReplyRequestMiddleware

    bot.session.middleware(ReplyRequestMiddleware(dispatcher["redis"]))

    logger.info("Запускаем Telegram-бота в режиме polling")
    log_cleanup = asyncio.create_task(clear_logs_monthly(log_file))
    from bot.notifications import notification_worker

    notifications = asyncio.create_task(notification_worker(bot, session_factory))
    try:
        await dispatcher.start_polling(
            bot,
            allowed_updates=["message", "callback_query", "inline_query"],
            handle_signals=False,
            close_bot_session=False,
        )
    finally:
        notifications.cancel()
        with suppress(asyncio.CancelledError):
            await notifications
        log_cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await log_cleanup
        from core.services.speech import close_speech

        await close_speech()
        await dispatcher.fsm.close()
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
