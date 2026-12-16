import json
import logging
from datetime import UTC, datetime
from uuid import uuid4

from aiogram import BaseMiddleware
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageReplyMarkup,
    EditMessageText,
    SendMessage,
)
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from bot.inline_markup import TaskInlineKeyboardMarkup
from bot.menu import ACTIONS, CANCEL, HELP, HOME, SECTIONS, TEAM_BUTTONS

logger = logging.getLogger(__name__)


def registry_key(bot_id, chat_id):
    return f"reply_navigation:{bot_id}:{chat_id}"


class ReplyRequestMiddleware(BaseRequestMiddleware):
    """Keep the callback handlers behind a regular Telegram reply keyboard."""

    def __init__(self, redis):
        self.redis = redis

    async def __call__(self, make_request, bot, method):
        if isinstance(
            method, AnswerCallbackQuery
        ) and method.callback_query_id.startswith("reply_"):
            if method.text and method.show_alert:
                chat_id = int(method.callback_query_id.split("_")[1])
                await bot.send_message(chat_id, method.text)
            return True
        markup = getattr(method, "reply_markup", None)
        chat_id = getattr(method, "chat_id", None)
        if not isinstance(chat_id, int) or chat_id <= 0:
            return await make_request(bot, method)
        key = registry_key(bot.id, chat_id)
        entries = None
        text = getattr(method, "text", None)
        if isinstance(markup, TaskInlineKeyboardMarkup):
            return await make_request(bot, method)
        if isinstance(markup, InlineKeyboardMarkup):
            entries = {}
            rows = []
            for row in markup.inline_keyboard:
                buttons = []
                for button in row:
                    if not (button.callback_data or button.url):
                        continue
                    label = button.text
                    while label in entries:
                        label += " ·"
                    entries[label] = {"data": button.callback_data, "url": button.url}
                    buttons.append(KeyboardButton(text=label))
                if buttons:
                    rows.append(buttons)
            rows.extend(
                [
                    [KeyboardButton(text=HOME), KeyboardButton(text=HELP)],
                    [KeyboardButton(text=CANCEL)],
                ]
            )
            reply = ReplyKeyboardMarkup(
                keyboard=rows, resize_keyboard=True, is_persistent=True
            )
            if isinstance(method, EditMessageReplyMarkup):
                previous = await self.redis.get(key)
                previous = json.loads(previous) if previous else {}
                text = previous.get("text") or "Выбери действие."
                method = SendMessage(chat_id=chat_id, text=text, reply_markup=reply)
            elif isinstance(method, EditMessageText):
                method = SendMessage(
                    chat_id=chat_id,
                    text=method.text,
                    reply_markup=reply,
                    parse_mode=method.parse_mode,
                )
            else:
                method = method.model_copy(update={"reply_markup": reply})
        elif isinstance(markup, ReplyKeyboardMarkup):
            entries = {}
        result = await make_request(bot, method)
        if entries is not None and isinstance(result, Message):
            await self.redis.set(
                key,
                json.dumps(
                    {
                        "entries": entries,
                        "message_id": result.message_id,
                        "text": text or result.caption or "Выбери действие.",
                    },
                    ensure_ascii=False,
                ),
                ex=86400,
            )
        return result


class ReplyInputMiddleware(BaseMiddleware):
    def __init__(self, dispatcher):
        self.dispatcher = dispatcher

    async def __call__(self, handler, event, data):
        if (
            not isinstance(event, Message)
            or event.chat.type != "private"
            or not event.text
        ):
            return await handler(event, data)
        raw = await data["redis"].get(registry_key(data["bot"].id, event.chat.id))
        saved = json.loads(raw) if raw else {}
        selected = saved.get("entries", {}).get(event.text)
        known = event.text in {HOME, HELP, CANCEL, *SECTIONS, *ACTIONS, *TEAM_BUTTONS}
        if not selected and not known:
            return await handler(event, data)
        try:
            await event.delete()
        except TelegramAPIError as error:
            logger.warning(
                "Не удалось удалить нажатие кнопки: %s", type(error).__name__
            )
        if not selected:
            return await handler(event, data)
        if selected.get("url"):
            await event.answer(selected["url"])
            return
        message = Message(
            message_id=saved["message_id"],
            date=datetime.now(UTC),
            chat=event.chat,
            from_user=data["bot"]._me,
            text=saved.get("text", ""),
        ).as_(data["bot"])
        callback = CallbackQuery(
            id=f"reply_{event.chat.id}_{uuid4().hex}",
            from_user=event.from_user,
            chat_instance=str(event.chat.id),
            message=message,
            data=selected["data"],
        ).as_(data["bot"])
        return await self.dispatcher.propagate_event(
            update_type="callback_query", event=callback, **data
        )
