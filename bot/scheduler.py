import asyncio
import logging
import signal
from contextlib import suppress

from aiogram import Bot
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from bot.reports import tick
from core.config import BotSettings
from core.database import create_db_engine
from core.logging_config import LOG_PATH, clear_logs_monthly, setup_logging

logger = logging.getLogger(__name__)
# Постоянный идентификатор блокировки TaskBot в пределах одной базы PostgreSQL.
SCHEDULER_LOCK_ID = 0x5441534B424F54
POLL_INTERVAL = 30


async def run_scheduler(
    bot: Bot,
    sessions: async_sessionmaker[AsyncSession],
    engine: AsyncEngine,
    stop: asyncio.Event,
) -> None:
    async with engine.connect() as connection:
        acquired = await connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": SCHEDULER_LOCK_ID}
        )
        await connection.commit()
        if not acquired:
            logger.error("Другой экземпляр планировщика уже работает")
            raise RuntimeError("Планировщик TaskBot уже запущен для этой базы.")
        logger.info("Планировщик запущен")
        try:
            while not stop.is_set():
                # При потере соединения блокировка утрачена. Завершаем процесс,
                # чтобы новый экземпляр мог безопасно продолжить обработку.
                await connection.execute(text("SELECT 1"))
                await connection.commit()
                try:
                    await tick(bot, sessions)
                except Exception:
                    logger.exception("Не удалось обработать расписание")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=POLL_INTERVAL)
                except TimeoutError:
                    pass
        finally:
            with suppress(SQLAlchemyError):
                await connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": SCHEDULER_LOCK_ID}
                )
                await connection.commit()
            logger.info("Планировщик остановлен")


async def main() -> None:
    log_file = setup_logging(LOG_PATH.with_name("scheduler.log"))
    settings = BotSettings()
    engine = create_db_engine(settings)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    bot = Bot(token=settings.bot_token.get_secret_value())
    from redis.asyncio import Redis
    from bot.reply_navigation import ReplyRequestMiddleware

    redis = Redis(host=settings.redis_host, port=settings.redis_port)
    bot.session.middleware(ReplyRequestMiddleware(redis))
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        with suppress(NotImplementedError):
            loop.add_signal_handler(signum, stop.set)
    cleanup = asyncio.create_task(clear_logs_monthly(log_file))
    try:
        await run_scheduler(bot, sessions, engine, stop)
    except Exception:
        logger.exception("Планировщик завершился из-за ошибки")
        raise
    finally:
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup
        await redis.aclose()
        await bot.session.close()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
