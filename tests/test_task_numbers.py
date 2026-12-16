from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.filters import CommandObject
from aiogram.types import Message

from bot.handlers.tasks import (
    CommentAction, TaskNavigation, navigate_tasks, set_deadline, show_task, task_comments,
)
from sqlalchemy import delete

from core.models import Task, TaskEvent
from core.services.admin_edit import edit_task
from core.services.tasks import add_comment, create_task
from core.services.users import upsert_user
from test_users import sessions


@pytest.mark.asyncio
async def test_personal_numbers_in_comments_commands_and_old_buttons(sessions, monkeypatch):
    async with sessions.begin() as session:
        for uid in (11, 22):
            await upsert_user(session, telegram_id=uid, first_name="Тест", username=None)
        for i in range(4):
            await create_task(session, user_id=11, title=f"Чужая {i}")
        mine = await create_task(session, user_id=22, title="Моя")
        assert (mine.id, mine.number) == (5, 1)
        await add_comment(session, user_id=22, task_id=mine.id, body="Текст")
        for i in range(4):
            await create_task(session, user_id=22, title=f"Другая {i}")

    send = AsyncMock()
    async with Bot("123456:test") as bot:
        monkeypatch.setattr(bot.session, "make_request", send)
        message = Message(
            message_id=1, date=datetime.now(UTC), chat={"id": 22, "type": "private"},
            from_user={"id": 22, "is_bot": False, "first_name": "Тест"},
        ).as_(bot)
        callback = SimpleNamespace(message=message, from_user=message.from_user, answer=AsyncMock())
        await task_comments(callback, CommentAction(task_id=mine.id, action="view"), AsyncMock(), sessions)
        reply = send.await_args.args[1]
        assert reply.text.startswith("Комментарии к задаче №1\n")
        assert "Текст" in reply.text
        button = reply.reply_markup.inline_keyboard[-1][0]
        navigation = TaskNavigation.unpack(button.callback_data)
        assert navigation.number == mine.id
        await navigate_tasks(callback, navigation, sessions)
        assert send.await_args.args[1].text.startswith("Задача №1\nМоя\n")
        await show_task(message, CommandObject(command="task", args="5"), sessions)
        assert send.await_args.args[1].text.startswith("Задача №5\nДругая 3\n")
        await set_deadline(message, CommandObject(command="deadline", args="1 2030-01-01 13:00"), sessions)
        assert send.await_args.args[1].text.startswith("Задача №1\nМоя\n")
    async with sessions() as session:
        assert (await session.get(Task, 1)).due_at is None
        assert (await session.get(Task, mine.id)).due_at is not None


@pytest.mark.asyncio
async def test_number_survives_retries_deletion_and_owner_change(sessions):
    async with sessions.begin() as session:
        for uid in (11, 22):
            await upsert_user(session, telegram_id=uid, first_name="Тест", username=None)
        for _ in range(2):
            first = await create_task(session, user_id=11, title="А", creation_key="same")
            assert first.number == 1
        removed = await create_task(session, user_id=11, title="Б")
        assert removed.number == 2
        await session.execute(delete(TaskEvent).where(TaskEvent.task_id == removed.id))
        await session.delete(removed)
        await session.flush()
        moved = await create_task(session, user_id=22, title="В")
        await edit_task(session, moved, {"user_id": "11", "title": "В"})
        assert moved.number == 3
        assert first.number == 1
        assert (await create_task(session, user_id=22, title="Г")).number == 2
