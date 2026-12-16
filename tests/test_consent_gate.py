from unittest.mock import AsyncMock
from datetime import UTC, datetime
import pytest
from aiogram import Bot
from aiogram.types import Message, CallbackQuery, ReplyKeyboardRemove
from test_users import sessions
from core.models import TermsVersion
from core.services.users import upsert_user
from bot.terms_middleware import TermsMiddleware


@pytest.mark.asyncio
async def test_old_consent_blocks_every_business_message_and_callback(sessions):
    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Test", username=None)
        session.add(
            TermsVersion(
                version="new",
                url_terms="https://example.org/t",
                url_privacy="https://example.org/p",
                is_current=True,
            )
        )
    middleware = TermsMiddleware()
    handler = AsyncMock()
    async with Bot("123456:test") as bot:
        bot.session.make_request = AsyncMock()
        data = {"bot": bot, "session_factory": sessions}
        for text in (
            "Профиль",
            "Удалить профиль",
            "Соглашение",
            "Моё согласие",
            "/delete_me",
            "/consent",
            "/export_consent",
            "/terms",
            "Купить хлеб",
        ):
            message = Message(
                message_id=1,
                date=datetime.now(UTC),
                chat={"id": 1001, "type": "private"},
                from_user={"id": 1001, "is_bot": False, "first_name": "Test"},
                text=text,
            ).as_(bot)
            await middleware(handler, message, data)
            assert isinstance(
                bot.session.make_request.await_args.args[1].reply_markup,
                ReplyKeyboardRemove,
            )
        for action in (
            "delete_profile",
            "keep_profile",
            "task:1:completed",
            "team:1:show:0",
        ):
            query = CallbackQuery(
                id="test",
                from_user={"id": 1001, "is_bot": False, "first_name": "Test"},
                chat_instance="test",
                message=message,
                data=action,
            ).as_(bot)
            await middleware(handler, query, data)
        handler.assert_not_awaited()
        message = message.model_copy(update={"text": "/start"}).as_(bot)
        await middleware(handler, message, data)
        handler.assert_awaited_once()
