import asyncio
from time import time
from unittest.mock import AsyncMock, Mock

from aiogram.types import Message, ReplyKeyboardMarkup

from bot.handlers.drafts import discard
from bot.handlers.start import handle_delete


def callback_for(data, callback_id="reply_42_test"):
    message = Mock(spec=Message)
    message.answer = AsyncMock()
    message.edit_reply_markup = AsyncMock()
    message.edit_text = AsyncMock()
    return Mock(id=callback_id, data=data, message=message, answer=AsyncMock())


def test_cancel_draft_restores_reply_keyboard_but_keeps_inline_behavior():
    for synthetic in (True, False):
        callback = callback_for("discard_ai:x", "reply_42_test" if synthetic else "123")
        state = AsyncMock()
        state.get_data.return_value = {"ai_task": {"nonce": "x", "expires": time() + 60}}
        asyncio.run(discard(callback, state))
        state.update_data.assert_awaited_once_with(ai_task={}, ai_input=None)
        if synthetic:
            callback.message.edit_reply_markup.assert_not_awaited()
            assert isinstance(callback.message.answer.await_args.kwargs["reply_markup"], ReplyKeyboardMarkup)
        else:
            callback.message.edit_reply_markup.assert_awaited_once_with(reply_markup=None)


def test_keep_profile_replaces_delete_confirmation_keyboard():
    callback = callback_for("keep_profile")
    asyncio.run(handle_delete(callback, None, AsyncMock()))
    callback.message.edit_text.assert_not_awaited()
    markup = callback.message.answer.await_args.kwargs["reply_markup"]
    assert isinstance(markup, ReplyKeyboardMarkup)
    assert all(button.text != "Удалить мои данные" for row in markup.keyboard for button in row)
