from aiogram import BaseMiddleware
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bot.handlers.start import AcceptTerms
from bot.menu import ACTIONS
from core.services.terms import profile_access


class TermsMiddleware(BaseMiddleware):
    async def __call__(self, handler, event: Message | CallbackQuery, data: dict):
        message = event.message if isinstance(event, CallbackQuery) else event
        user = event.from_user
        if message is None or message.chat.type != "private" or user is None:
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            if event.data in {"delete_profile", "keep_profile"}:
                return await handler(event, data)
            onboarding = await AcceptTerms.filter()(event)
        else:
            public_commands = ("terms", "consent", "export_consent", "delete_me")
            menu_action = ACTIONS.get(event.text)
            if (menu_action and menu_action[0] in public_commands) or await Command(*public_commands)(event, data["bot"]):
                return await handler(event, data)

            onboarding = (menu_action and menu_action[0] == "start") or await Command("start")(
                event, data["bot"]
            )

        async with data["session_factory"]() as session:
            blocked, accepted = await profile_access(session, user.id)

        if blocked:
            prompt = "Профиль заблокирован администратором."
        elif onboarding or accepted:
            return await handler(event, data)
        else:
            prompt = "Чтобы пользоваться ботом, отправь /start и прими соглашение."
        if isinstance(event, CallbackQuery):
            await event.answer(prompt, show_alert=True)
        else:
            await event.answer(prompt)
