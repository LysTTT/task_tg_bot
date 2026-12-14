from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.memory import MemoryStorage
from pydantic import SecretStr

from bot.handlers import drafts


@pytest.fixture(autouse=True)
def skip_metrics_in_unit_tests(monkeypatch):
    monkeypatch.setattr(drafts, "record_parse_result", AsyncMock())


@pytest.mark.asyncio
async def test_clarification_uses_original_task_until_expiry(monkeypatch):
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1))
    prepare = AsyncMock()
    monkeypatch.setattr(drafts, "prepare_draft", prepare)
    message = SimpleNamespace(text="завтра в 18:00", from_user=SimpleNamespace(id=1))
    settings = SimpleNamespace(gemini_api_key=SecretStr("test"))
    await state.update_data(ai_input={"text": "Купить хлеб", "expires": time() + 60})
    await drafts.draft_text(message, settings, state, None)
    assert "Купить хлеб" in prepare.await_args.kwargs["text"]
    assert "завтра в 18:00" in prepare.await_args.kwargs["text"]
    await state.update_data(ai_input={"text": "Купить хлеб", "expires": time() - 1})
    await drafts.draft_text(message, settings, state, None)
    assert prepare.await_args.kwargs["text"] == message.text


@pytest.mark.asyncio
async def test_unclear_deadline_invalidates_old_card_and_keeps_question(monkeypatch):
    from unittest.mock import MagicMock
    from core.services.gemini import TaskDraft

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1))
    await state.update_data(ai_task={"nonce": "old", "expires": time() + 60})
    sessions = MagicMock()
    monkeypatch.setattr(drafts, "get_user", AsyncMock(return_value=SimpleNamespace(timezone="Europe/Moscow")))
    monkeypatch.setattr(drafts, "parse_task", AsyncMock(return_value=TaskDraft(
        kind="unclear_deadline", title="Купить хлеб", due_at=None,
    )))
    message = SimpleNamespace(answer=AsyncMock())
    await drafts.prepare_draft(message, None, state, sessions, user_id=1, text="Купить хлеб позже")
    data = await state.get_data()
    assert data["ai_task"] == {}
    assert data["ai_input"]["text"] == "Купить хлеб позже"
    assert data["ai_input"]["expires"] > time()


@pytest.mark.asyncio
async def test_failed_parse_retains_input_for_retry(monkeypatch):
    from unittest.mock import MagicMock
    from core.services.gemini import TaskDraft

    state = FSMContext(MemoryStorage(), StorageKey(bot_id=1, chat_id=1, user_id=1))
    monkeypatch.setattr(drafts, "get_user", AsyncMock(return_value=SimpleNamespace(timezone="Europe/Moscow")))
    parse = AsyncMock(side_effect=[TimeoutError(), TaskDraft(kind="task", title="Купить хлеб", due_at=None)])
    monkeypatch.setattr(drafts, "parse_task", parse)
    message = SimpleNamespace(answer=AsyncMock())
    sessions = MagicMock()
    await drafts.prepare_draft(message, None, state, sessions, user_id=1, text="Купить хлеб")
    saved = (await state.get_data())["ai_task"]
    assert saved["text"] == "Купить хлеб"
    assert message.answer.await_args.kwargs["reply_markup"].inline_keyboard[0][0].text == "Повторить разбор"
    await drafts.prepare_draft(message, None, state, sessions, user_id=1, text=saved["text"])
    saved = (await state.get_data())["ai_task"]
    assert "draft" in saved
    assert "text" not in saved
