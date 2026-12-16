from aiogram import BaseMiddleware, Dispatcher
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from redis.asyncio import Redis

from bot.handlers import drafts, menu, search, start, tasks, teams, task_picker
from bot.terms_middleware import TermsMiddleware
from bot.reply_navigation import ReplyInputMiddleware


class DuplicateUpdateMiddleware(BaseMiddleware):
    async def __call__(self, handler, event, data):
        redis = data["redis"]
        key = f"telegram_update:{data['bot'].id}:{event.update_id}"
        async with redis.lock(key + ":lock", timeout=600, blocking_timeout=5):
            if await redis.exists(key):
                return None
            result = await handler(event, data)
            await redis.set(key, "1", ex=86400)
            return result


def create_dispatcher(settings, sessions):
    redis = Redis(host=settings.redis_host, port=settings.redis_port)
    storage = RedisStorage(
        redis,
        key_builder=DefaultKeyBuilder(with_bot_id=True),
        state_ttl=900,
        data_ttl=900,
    )
    dispatcher = Dispatcher(
        storage=storage,
        redis=redis,
        settings=settings,
        session_factory=sessions,
        events_isolation=storage.create_isolation(lock_kwargs={"timeout": 600}),
    )
    dispatcher.update.outer_middleware(DuplicateUpdateMiddleware())
    middleware = TermsMiddleware()
    dispatcher.message.outer_middleware(ReplyInputMiddleware(dispatcher))
    dispatcher.message.outer_middleware(middleware)
    dispatcher.callback_query.outer_middleware(middleware)
    dispatcher.include_routers(
        start.router,
        menu.router,
        teams.router,
        task_picker.router,
        tasks.router,
        search.router,
        drafts.router,
    )
    return dispatcher
