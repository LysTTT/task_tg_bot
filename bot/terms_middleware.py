from aiogram import BaseMiddleware
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove

from bot.handlers.start import AcceptTerms
from core.services.terms import profile_access


class TermsMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: Message | CallbackQuery, data: dict):
        message = event.message if isinstance(event, CallbackQuery) else event
        user = event.from_user
        if message is None or message.chat.type != "private" or user is None:
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            onboarding = await AcceptTerms.filter()(event)
        else:
            onboarding = await Command(
                "start"
            )(event, data["bot"])

        async with data["session_factory"]() as session:
            blocked, accepted = await profile_access(session, user.id)

        if blocked:
            prompt = "Профиль заблокирован администратором."
        elif onboarding or accepted:
            if onboarding and not accepted and isinstance(event, Message):
                await event.answer(
                    "Для продолжения необходимо принять действующее соглашение.",
                    reply_markup=ReplyKeyboardRemove(),
                )
            return await handler(event, data)
        else:
            prompt = "Чтобы пользоваться ботом, отправь /start и прими соглашение."
        if isinstance(event, CallbackQuery):
            await event.answer(prompt, show_alert=True)
        else:
            await event.answer(prompt, reply_markup=ReplyKeyboardRemove())
