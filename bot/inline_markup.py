from aiogram.types import InlineKeyboardMarkup
from pydantic import Field


class TaskInlineKeyboardMarkup(InlineKeyboardMarkup):
    # This internal marker never enters a Telegram API payload.
    keep_inline: bool = Field(default=True, exclude=True)
