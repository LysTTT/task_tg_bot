from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import Settings
from core.database import create_db_engine
from unittest.mock import AsyncMock

from bot.reports import deliver
from core.models import Base, Delivery, Task, TaskEvent, TaskStatus, TermsVersion, User
from core.services.tasks import change_status, create_task
from core.services.terms import accept_current_terms, has_current_consent
from core.services.users import delete_user, upsert_user


@pytest.fixture(autouse=True)
def mock_task_label_provider(monkeypatch):
    import json
    from core.services import task_labels
    async def labels(settings, payload):
        entries=json.loads(payload["contents"][0]["parts"][0]["text"])
        return json.dumps({"labels":[{"id":entry["id"],"short_title":" ".join(entry["title"].split()[:2])} for entry in entries]},ensure_ascii=False)
    monkeypatch.setattr(task_labels,"generate_json",labels)


@pytest_asyncio.fixture
async def sessions() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_db_engine(Settings())
    try:
        async with engine.connect() as connection:
            transaction = await connection.begin()
            try:
                schema = "test_users_" + uuid4().hex
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                await connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
                await connection.run_sync(Base.metadata.create_all)
                yield async_sessionmaker(
                    connection,
                    expire_on_commit=False,
                    join_transaction_mode="create_savepoint",
                )
            finally:
                await transaction.rollback()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_registration_preserves_settings_and_rolls_back_errors(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions.begin() as session:
        user = await upsert_user(
            session, telegram_id=1001, first_name="Анна", username="anna"
        )
        assert user.timezone == "Europe/Moscow"
        assert user.created_at is not None
        registered_at = user.created_at
        user.timezone = "Asia/Yekaterinburg"
        user.is_blocked = True

    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Аня", username=None)

    with pytest.raises(RuntimeError, match="Проверка отката"):
        async with sessions.begin() as session:
            await upsert_user(session, telegram_id=1002, first_name="Тест", username=None)
            raise RuntimeError("Проверка отката")

    async with sessions() as session:
        assert await session.scalar(select(func.count()).select_from(User)) == 1
        user = await session.get(User, 1001)
        assert user is not None
        assert user.first_name == "Аня"
        assert user.username is None
        assert user.timezone == "Asia/Yekaterinburg"
        assert user.is_blocked
        assert user.created_at == registered_at
        assert user.terms_version is None
        assert await session.get(User, 1002) is None


@pytest.mark.asyncio
async def test_accept_terms_rejects_old_version_and_preserves_acceptance_time(sessions):
    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        old = TermsVersion(
            version="1.0", url_terms="https://example.org/terms",
            url_privacy="https://example.org/privacy",
        )
        current = TermsVersion(
            version="2.0", url_terms="https://example.org/terms",
            url_privacy="https://example.org/privacy", is_current=True,
        )
        session.add_all([old, current])

    async with sessions.begin() as session:
        assert not await accept_current_terms(session, telegram_id=1001, terms_id=old.id)
        assert not await has_current_consent(session, 1001)
        user = await session.get(User, 1001)
        assert user.terms_version is None
        assert await accept_current_terms(session, telegram_id=1001, terms_id=current.id)
        assert user.terms_version == "2.0"
        assert user.terms_accepted_at is not None

        # now() одинаково для всех сессий внутри внешней транзакции теста.
        accepted_at = datetime(2020, 1, 1, tzinfo=UTC)
        user.terms_accepted_at = accepted_at

    async with sessions.begin() as session:
        assert await accept_current_terms(session, telegram_id=1001, terms_id=current.id)
        user = await session.get(User, 1001)
        assert user.terms_accepted_at == accepted_at
        assert await has_current_consent(session, 1001)
        version = await session.get(TermsVersion, current.id)
        version.is_current = False
        assert not await has_current_consent(session, 1001)


@pytest.mark.asyncio
async def test_create_task_and_event_share_transaction(sessions):
    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)

    async with sessions.begin() as session:
        task = await create_task(session, user_id=1001, title="  Купить хлеб  ")
        task_id = task.id

    with pytest.raises(RuntimeError, match="Проверка отката"):
        async with sessions.begin() as session:
            await create_task(session, user_id=1001, title="Отменённая вставка")
            await session.flush()
            raise RuntimeError("Проверка отката")

    async with sessions() as session:
        task = (await session.scalars(select(Task))).one()
        event = (await session.scalars(select(TaskEvent))).one()
        assert (task.id, task.user_id, task.title, task.status) == (
            task_id, 1001, "Купить хлеб", TaskStatus.NEW
        )
        assert (event.task_id, event.old_status, event.new_status) == (
            task_id, None, TaskStatus.NEW
        )


@pytest.mark.asyncio
async def test_task_ownership_delivery_and_profile_deletion(sessions):
    async with sessions.begin() as session:
        owner = await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        await upsert_user(session, telegram_id=1002, first_name="Иван", username=None)
        session.add(TermsVersion(
            version="test-delivery", url_terms="https://example.org/terms",
            url_privacy="https://example.org/privacy", is_current=True,
        ))
        await session.flush()
        owner.terms_version = "test-delivery"
        owner.terms_accepted_at = datetime.now(UTC)
        task = await create_task(session, user_id=1001, title="Задача Анны")

    async with sessions.begin() as session:
        assert await change_status(
            session, user_id=1002, task_id=task.id, status=TaskStatus.COMPLETED
        ) is None
        await change_status(session, user_id=1001, task_id=task.id, status=TaskStatus.COMPLETED)
        await change_status(session, user_id=1001, task_id=task.id, status=TaskStatus.COMPLETED)

    bot = AsyncMock()
    now = datetime.now(UTC)
    await deliver(bot, sessions, 1002, "test-reminder", now, "Напоминание")
    for _ in range(2):
        await deliver(bot, sessions, 1001, "test-reminder", now, "Напоминание")
    bot.send_message.assert_awaited_once()

    async with sessions.begin() as session:
        events = (await session.scalars(
            select(TaskEvent).where(TaskEvent.task_id == task.id).order_by(TaskEvent.id)
        )).all()
        assert [(event.old_status, event.new_status) for event in events] == [
            (None, TaskStatus.NEW),
            (TaskStatus.NEW, TaskStatus.COMPLETED),
        ]
        await delete_user(session, 1001)

    async with sessions() as session:
        assert await session.get(User, 1001) is None
        assert await session.get(User, 1002) is not None
        assert await session.get(Task, task.id) is None
        assert await session.scalar(select(TaskEvent.id)) is None
        assert await session.scalar(select(Delivery.key)) is None


@pytest.mark.asyncio
async def test_plain_text_uses_gemini_before_creating_task(sessions, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    from aiogram import Bot, Dispatcher
    from aiogram.types import Update
    from pydantic import SecretStr

    from bot.handlers import drafts, menu, start, tasks
    from bot.terms_middleware import TermsMiddleware
    from core.services.gemini import TaskDraft

    async with sessions.begin() as session:
        user = await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        session.add(TermsVersion(
            version="test-ai", url_terms="https://example.org/terms",
            url_privacy="https://example.org/privacy", is_current=True,
        ))
        await session.flush()
        user.terms_version = "test-ai"
        user.terms_accepted_at = datetime.now(UTC)
        user.timezone = "Europe/Moscow"

    bread_task = TaskDraft.model_validate_json(
        '{"kind":"task","title":"Купить хлеб","due_at":"2026-12-18T18:00:00+03:00"}'
    )
    parse = AsyncMock(side_effect=[TaskDraft(kind="not_task", title="", due_at=None), bread_task, bread_task])
    monkeypatch.setattr(drafts, "parse_task", parse)
    transcript = "Купить хлеб восемнадцатого декабря в шесть вечера."
    transcribe = AsyncMock(side_effect=[transcript, ""])
    monkeypatch.setattr(drafts, "transcribe_voice", transcribe)
    monkeypatch.setattr(Bot, "download", AsyncMock(side_effect=[BytesIO(b"voice"), BytesIO(b"voice")]))
    send = AsyncMock()
    sender = {"id": 1001, "is_bot": False, "first_name": "Анна"}
    message = {"chat": {"id": 1001, "type": "private"}, "date": 1794981600}
    dispatcher = Dispatcher(
        settings=SimpleNamespace(gemini_api_key=SecretStr("test"), gemini_model="test-model"),
        session_factory=sessions,
    )
    dispatcher.message.outer_middleware(TermsMiddleware())
    dispatcher.callback_query.outer_middleware(TermsMiddleware())
    routers = (start.router, menu.router, tasks.router, drafts.router)
    dispatcher.include_routers(*routers)

    try:
        async with Bot("123456:test") as bot:
            monkeypatch.setattr(bot.session, "make_request", send)
            for index, text in enumerate(("/start", "Помощь", "Настройки", "Утренний отчёт", "09:15", "Главное меню"), 10):
                await dispatcher.feed_update(bot, Update(
                    update_id=index,
                    message={**message, "message_id": index, "from": sender, "text": text},
                ))
                response = send.await_args.args[1]
                if text == "/start":
                    assert response.reply_markup.keyboard[0][0].text == "Задачи"
                elif text == "Помощь":
                    assert "«Изменить срок»" in response.text
                elif text == "09:15":
                    assert "09:15" in response.text
            parse.assert_not_awaited()

            for index, text in enumerate(("Привет!", "Купить хлеб 18 декабря в 6 вечера"), 1):
                update = Update(
                    update_id=index,
                    message={**message, "message_id": index, "from": sender, "text": text},
                )
                await dispatcher.feed_update(bot, update)
                assert parse.await_args.kwargs["text"] == text
                async with sessions() as session:
                    assert await session.scalar(select(func.count()).select_from(Task)) == 0

            preview = send.await_args.args[1]
            assert "18.12.2026 18:00" in preview.text
            save_button = preview.reply_markup.inline_keyboard[0][0]
            await dispatcher.feed_update(bot, Update(
                update_id=3,
                callback_query={
                    "id": "save-test", "from": sender, "chat_instance": "test",
                    "message": {**message, "message_id": 3, "text": preview.text},
                    "data": save_button.callback_data,
                },
            ))
            await dispatcher.feed_update(bot, Update(
                update_id=20,
                message={**message, "message_id": 20, "from": sender, "text": "Все задачи"},
            ))
            listing = send.await_args.args[1]
            open_button = listing.reply_markup.inline_keyboard[0][0]
            assert open_button.text == "Купить хлеб"
            await dispatcher.feed_update(bot, Update(
                update_id=21,
                callback_query={
                    "id": "open-test", "from": sender, "chat_instance": "test",
                    "message": {**message, "message_id": 20, "text": listing.text},
                    "data": open_button.callback_data,
                },
            ))
            assert "Срок: 18.12.2026 18:00" in send.await_args.args[1].text
            assert parse.await_count == 2
            for index, rule in enumerate(("choose", "daily", "off"), 40):
                callback_data = tasks.RecurrenceAction(
                    task_id=tasks.TaskNavigation.unpack(open_button.callback_data).number, rule=rule,
                ).pack()
                await dispatcher.feed_update(bot, Update(
                    update_id=index,
                    callback_query={
                        "id": f"recurrence-{index}", "from": sender, "chat_instance": "test",
                        "message": {**message, "message_id": 20, "text": listing.text},
                        "data": callback_data,
                    },
                ))
                response = send.await_args.args[1]
                if rule == "choose":
                    assert response.reply_markup.inline_keyboard[0][0].text == "Каждый день"
                elif rule == "daily":
                    assert "Повтор: Каждый день" in response.text
                else:
                    assert "Повтор:" not in response.text

            await dispatcher.feed_update(bot, Update(
                update_id=45,
                callback_query={
                    "id": "comment-add", "from": sender, "chat_instance": "test",
                    "message": {**message, "message_id": 20, "text": listing.text},
                    "data": tasks.CommentAction(task_id=tasks.TaskNavigation.unpack(open_button.callback_data).number, action="add").pack(),
                },
            ))
            await dispatcher.feed_update(bot, Update(
                update_id=46,
                message={**message, "message_id": 46, "from": sender, "text": "Купить в соседнем магазине"},
            ))
            assert send.await_args.args[1].text == "Комментарий сохранён."
            assert parse.await_count == 2
            await dispatcher.feed_update(bot, Update(
                update_id=47,
                callback_query={
                    "id": "comment-view", "from": sender, "chat_instance": "test",
                    "message": {**message, "message_id": 20, "text": listing.text},
                    "data": tasks.CommentAction(task_id=tasks.TaskNavigation.unpack(open_button.callback_data).number, action="view").pack(),
                },
            ))
            assert "Купить в соседнем магазине" in send.await_args.args[1].text

            for index in (30, 32):
                await dispatcher.feed_update(bot, Update(
                    update_id=index,
                    message={
                        **message, "message_id": index, "from": sender,
                        "voice": {"file_id": "voice", "file_unique_id": "voice", "duration": 5, "file_size": 5},
                    },
                ))
                prompt = send.await_args.args[1]
                button = prompt.reply_markup.inline_keyboard[0][0]
                assert button.text == "Распознать голосовое"
                await dispatcher.feed_update(bot, Update(
                    update_id=index + 1,
                    callback_query={
                        "id": f"voice-{index}", "from": sender, "chat_instance": "test",
                        "message": {**message, "message_id": index, "text": prompt.text},
                        "data": button.callback_data,
                    },
                ))
                response = send.await_args.args[1]
                if index == 30:
                    assert f"Распознано: {transcript}" in response.text
                    assert "Срок: 18.12.2026 18:00" in response.text
                else:
                    assert "Не удалось разобрать речь" in response.text
            assert transcribe.await_count == 2
            assert parse.await_count == 3
            assert parse.await_args.kwargs == {"text": transcript}
    finally:
        # Роутеры уровня модуля могут подключаться только к одному диспетчеру.
        dispatcher.sub_routers.clear()
        for router in routers:
            router._parent_router = None

    async with sessions() as session:
        task = (await session.scalars(select(Task))).one()
        assert (task.title, task.due_at) == ("Купить хлеб", datetime(2026, 12, 18, 15, tzinfo=UTC))
        assert (await session.scalars(select(TaskEvent))).one().task_id == task.id
        assert (await session.get(User, 1001)).morning_report_time.strftime("%H:%M") == "09:15"


@pytest.mark.asyncio
async def test_postpone_rejects_stale_clicks_foreign_and_closed_tasks(sessions):
    from datetime import timedelta
    from core.services.tasks import postpone_task

    original = datetime(2026, 12, 18, 15, tzinfo=UTC)
    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        await upsert_user(session, telegram_id=1002, first_name="Иван", username=None)
        task = await create_task(session, user_id=1001, title="Купить хлеб")
        task.due_at = original
        task_id = task.id

    async with sessions.begin() as session:
        assert await postpone_task(session, user_id=1002, task_id=task_id,
            expected_deadline=int(original.timestamp()), due_at=original + timedelta(hours=1)) is None
        changed = await postpone_task(session, user_id=1001, task_id=task_id,
            expected_deadline=int(original.timestamp()), due_at=original + timedelta(hours=1))
        assert changed.status == TaskStatus.POSTPONED
        assert changed.due_at == original + timedelta(hours=1)

    async with sessions.begin() as session:
        assert await postpone_task(session, user_id=1001, task_id=task_id,
            expected_deadline=int(original.timestamp()), due_at=original + timedelta(hours=2)) is None
        await change_status(session, user_id=1001, task_id=task_id, status=TaskStatus.COMPLETED)
        assert await postpone_task(session, user_id=1001, task_id=task_id,
            expected_deadline=int((original + timedelta(hours=1)).timestamp()),
            due_at=original + timedelta(hours=2)) is None


@pytest.mark.asyncio
async def test_saving_same_draft_keeps_task_and_event_unique(sessions):
    due_at = datetime(2026, 12, 18, 15, tzinfo=UTC)
    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        task = await create_task(session, user_id=1001, title="Купить хлеб",
            due_at=due_at, creation_key="draft-1")
        task_id = task.id
    async with sessions.begin() as session:
        repeated = await create_task(session, user_id=1001, title="Повторный запрос",
            creation_key="draft-1")
        assert repeated.id == task_id
        assert repeated.title == "Купить хлеб"
        assert repeated.due_at == due_at
        assert await session.scalar(select(func.count()).select_from(Task)) == 1
        assert await session.scalar(select(func.count()).select_from(TaskEvent)) == 1
        other = await create_task(session, user_id=1001, title="Купить хлеб")
        assert other.id != task_id


@pytest.mark.asyncio
async def test_recurring_completion_is_atomic_and_next_task_is_unique(sessions):
    from datetime import timedelta
    from core.models import Recurrence
    from core.services.tasks import set_recurrence

    due = datetime.now(UTC).replace(hour=15, minute=0, second=0, microsecond=0) + timedelta(days=2)
    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        task = await create_task(session, user_id=1001, title="Полить цветы", due_at=due,
                                 recurrence=Recurrence.DAILY)
        task_id = task.id

    with pytest.raises(RuntimeError):
        async with sessions.begin() as session:
            await change_status(session, user_id=1001, task_id=task_id, status=TaskStatus.COMPLETED)
            raise RuntimeError("rollback")
    async with sessions.begin() as session:
        assert await session.scalar(select(func.count()).select_from(Task)) == 1
        assert (await session.get(Task, task_id)).status == TaskStatus.NEW
        await change_status(session, user_id=1001, task_id=task_id, status=TaskStatus.COMPLETED)
    async with sessions.begin() as session:
        await change_status(session, user_id=1001, task_id=task_id, status=TaskStatus.COMPLETED)
        assert await session.scalar(select(func.count()).select_from(Task)) == 2
        child = await session.scalar(select(Task).where(Task.creation_key == f"recurrence:{task_id}"))
        assert child.due_at == due + timedelta(days=1)
        assert child.status == TaskStatus.NEW
        assert child.recurrence == Recurrence.DAILY
        assert await session.scalar(select(func.count()).select_from(TaskEvent)) == 3
        await set_recurrence(session, user_id=1001, task_id=child.id, rule=None)
        await change_status(session, user_id=1001, task_id=child.id, status=TaskStatus.COMPLETED)
        assert await session.scalar(select(func.count()).select_from(Task)) == 2


@pytest.mark.asyncio
async def test_recurrence_rejects_task_without_deadline_and_foreign_owner(sessions):
    from core.models import Recurrence
    from core.services.tasks import set_recurrence

    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        task = await create_task(session, user_id=1001, title="Полить цветы")
        task_id = task.id
    async with sessions.begin() as session:
        assert await set_recurrence(session, user_id=1002, task_id=task_id, rule=Recurrence.DAILY) is None
        with pytest.raises(ValueError):
            await set_recurrence(session, user_id=1001, task_id=task_id, rule=Recurrence.DAILY)


@pytest.mark.asyncio
async def test_comments_are_private_deduplicated_and_deleted_with_profile(sessions):
    from core.models import TaskComment
    from core.services.tasks import add_comment

    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        await upsert_user(session, telegram_id=1002, first_name="Иван", username=None)
        task = await create_task(session, user_id=1001, title="Купить хлеб")
        task_id = task.id
    async with sessions.begin() as session:
        assert await add_comment(session, user_id=1002, task_id=task_id, body="Чужой") is None
        first = await add_comment(session, user_id=1001, task_id=task_id, body="  Список  ", message_id=50)
        assert first.body == "Список"
        repeated = await add_comment(session, user_id=1001, task_id=task_id, body="Повтор", message_id=50)
        assert repeated.id == first.id
        assert repeated.body == "Список"
        with pytest.raises(ValueError):
            await add_comment(session, user_id=1001, task_id=task_id, body=" " )
        with pytest.raises(ValueError):
            await add_comment(session, user_id=1001, task_id=task_id, body="а" * 1001)
        assert await session.scalar(select(func.count()).select_from(TaskComment)) == 1
        await delete_user(session, 1001)
        assert await session.scalar(select(func.count()).select_from(TaskComment)) == 0


@pytest.mark.asyncio
async def test_llm_request_metadata_is_recorded_and_erased_with_profile(sessions):
    from types import SimpleNamespace
    from core.models import LlmRequest
    from core.services.llm_requests import record_parse_result

    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
    settings = SimpleNamespace(gemini_model="test-model")
    await record_parse_result(sessions, settings, user_id=1001, from_voice=False, duration_ms=40)
    await record_parse_result(sessions, settings, user_id=1001, from_voice=True,
                              duration_ms=80, error_type="TimeoutError")
    async with sessions.begin() as session:
        rows = (await session.scalars(select(LlmRequest).order_by(LlmRequest.id))).all()
        assert [(row.status, row.input_kind, row.duration_ms, row.error_type) for row in rows] == [
            ("success", "text", 40, None), ("error", "voice", 80, "TimeoutError"),
        ]
        await delete_user(session, 1001)
        assert await session.scalar(select(func.count()).select_from(LlmRequest)) == 0


@pytest.mark.asyncio
async def test_search_enforces_owner_dates_status_and_literal_terms(sessions):
    from core.services.search import SearchFilters, find_tasks
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Asia/Tokyo")
    start = datetime(2026, 12, 15, tzinfo=zone)
    end = datetime(2026, 12, 16, tzinfo=zone)
    now = datetime(2026, 12, 15, 12, tzinfo=zone)
    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        await upsert_user(session, telegram_id=1002, first_name="Иван", username=None)
        match = await create_task(session, user_id=1001, title="Проверить документы", due_at=start)
        match_id = match.id
        await create_task(session, user_id=1002, title="Проверить документы", due_at=start)
        await create_task(session, user_id=1001, title="Документы следующего дня", due_at=end)
        closed = await create_task(session, user_id=1001, title="Сдать документы", due_at=start)
        closed.status = TaskStatus.COMPLETED
        no_date = await create_task(session, user_id=1001, title="Документы без срока")
        no_date_id = no_date.id
        literal = await create_task(session, user_id=1001, title="Скидка 100%")
        literal_id = literal.id
    filters = SearchFilters(kind="search", terms=["документ"], statuses=[TaskStatus.NEW],
        due_from=start, due_before=end, overdue=False, without_deadline=False)
    async with sessions() as session:
        found = await find_tasks(session, user_id=1001, filters=filters, now=now, page=1, page_size=8)
        assert [task.id for task in found] == [match_id]
        overdue = filters.model_copy(update={"due_from":None,"due_before":None,"statuses":[],"overdue":True})
        assert [task.id for task in await find_tasks(session, user_id=1001, filters=overdue, now=now, page=1, page_size=8)] == [match_id]
        timeless = filters.model_copy(update={"due_from":None,"due_before":None,"without_deadline":True})
        assert [task.id for task in await find_tasks(session, user_id=1001, filters=timeless, now=now, page=1, page_size=8)] == [no_date_id]
        escaped = filters.model_copy(update={"due_from":None,"due_before":None,"terms":["%"]})
        assert [task.id for task in await find_tasks(session, user_id=1001, filters=escaped, now=now, page=1, page_size=8)] == [literal_id]
        escaped.terms = ["' OR 1=1 --"]
        assert not await find_tasks(session, user_id=1001, filters=escaped, now=now, page=1, page_size=8)


@pytest.mark.asyncio
@pytest.mark.parametrize("search_entry", ["Поиск", "/search"])
async def test_search_menu_paginates_without_repeating_ai_request(sessions, monkeypatch, search_entry):
    from types import SimpleNamespace
    from aiogram import Bot, Dispatcher
    from aiogram.types import Update
    from pydantic import SecretStr
    from bot.handlers import drafts, menu, search, start, tasks
    from bot.terms_middleware import TermsMiddleware
    from core.services.search import SearchFilters

    async with sessions.begin() as session:
        user = await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        await upsert_user(session, telegram_id=1002, first_name="Иван", username=None)
        session.add(TermsVersion(version="search-test", url_terms="https://example.org/t",
                                 url_privacy="https://example.org/p", is_current=True))
        await session.flush()
        user.terms_version = "search-test"
        user.terms_accepted_at = datetime.now(UTC)
        for number in range(10):
            await create_task(session, user_id=1001, title=f"Документ {number}")
        await create_task(session, user_id=1002, title="Чужой документ")
    filters = SearchFilters(kind="search", terms=["документ"], statuses=[], due_from=None,
                            due_before=None, overdue=False, without_deadline=False)
    parse = AsyncMock(return_value=filters)
    monkeypatch.setattr(search, "parse_search", parse)
    send = AsyncMock()
    sender = {"id":1001, "is_bot":False, "first_name":"Анна"}
    message = {"chat":{"id":1001,"type":"private"},"date":1794981600}
    dispatcher = Dispatcher(session_factory=sessions,
        settings=SimpleNamespace(gemini_api_key=SecretStr("test"),gemini_model="test"))
    dispatcher.message.outer_middleware(TermsMiddleware())
    dispatcher.callback_query.outer_middleware(TermsMiddleware())
    routers = (start.router, menu.router, tasks.router, search.router, drafts.router)
    dispatcher.include_routers(*routers)
    try:
        async with Bot("123456:test") as bot:
            monkeypatch.setattr(bot.session, "make_request", send)
            for index, text in enumerate((search_entry, "покажи задачи про документы"), 1):
                await dispatcher.feed_update(bot, Update(update_id=index,
                    message={**message,"message_id":index,"from":sender,"text":text}))
            page = send.await_args.args[1]
            assert "Чужой" not in page.text
            next_button = page.reply_markup.inline_keyboard[-1][0]
            assert next_button.text == "Дальше"
            await dispatcher.feed_update(bot, Update(update_id=3,callback_query={
                "id":"next","from":sender,"chat_instance":"test",
                "message":{**message,"message_id":3,"text":page.text},"data":next_button.callback_data,
            }))
            page = send.await_args.args[1]
            assert "Чужой" not in page.text
            assert page.reply_markup.inline_keyboard[-1][0].text == "Назад"
            assert len(page.reply_markup.inline_keyboard) == 3
            parse.assert_awaited_once()
    finally:
        dispatcher.sub_routers.clear()
        for router in routers:
            router._parent_router = None


@pytest.mark.asyncio
async def test_scheduler_allows_one_worker_and_releases_lock(sessions, monkeypatch):
    import asyncio
    from bot import scheduler

    monkeypatch.setattr(scheduler, "SCHEDULER_LOCK_ID", uuid4().int % (2**60))
    ready = asyncio.Event()
    stop = asyncio.Event()
    async def run_tick(*args):
        ready.set()
    tick = AsyncMock(side_effect=run_tick)
    monkeypatch.setattr(scheduler, "tick", tick)
    engine = create_db_engine(Settings())
    worker = asyncio.create_task(scheduler.run_scheduler(AsyncMock(), sessions, engine, stop))
    try:
        await asyncio.wait_for(ready.wait(), timeout=5)
        with pytest.raises(RuntimeError, match="уже запущен"):
            await scheduler.run_scheduler(AsyncMock(), sessions, engine, asyncio.Event())
    finally:
        stop.set()
        try:
            await asyncio.wait_for(worker, timeout=5)
            await scheduler.run_scheduler(AsyncMock(), sessions, engine, stop)
        finally:
            await engine.dispose()
    assert tick.await_count == 1


@pytest.mark.asyncio
async def test_scheduler_continues_after_tick_failure(sessions, monkeypatch):
    import asyncio
    from bot import scheduler

    stop = asyncio.Event()
    attempts = 0
    async def run_tick(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary tick failure")
        stop.set()
    monkeypatch.setattr(scheduler, "tick", run_tick)
    monkeypatch.setattr(scheduler, "SCHEDULER_LOCK_ID", uuid4().int % (2**60))
    monkeypatch.setattr(scheduler, "POLL_INTERVAL", 0.01)
    engine = create_db_engine(Settings())
    try:
        await asyncio.wait_for(scheduler.run_scheduler(AsyncMock(), sessions, engine, stop), timeout=5)
    finally:
        await engine.dispose()
    assert attempts == 2


@pytest.mark.asyncio
async def test_scheduler_delivers_without_polling_and_deduplicates_after_restart(sessions, monkeypatch):
    import asyncio
    from bot import reports, scheduler

    now = datetime.now(UTC)
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    monkeypatch.setattr(reports, "datetime", Clock)
    monkeypatch.setattr(scheduler, "SCHEDULER_LOCK_ID", uuid4().int % (2**60))
    async with sessions.begin() as session:
        user = await upsert_user(session, telegram_id=1001, first_name="Анна", username=None)
        session.add(TermsVersion(version="scheduler-test", url_terms="https://example.org/t",
                                 url_privacy="https://example.org/p", is_current=True))
        await session.flush()
        user.terms_version = "scheduler-test"
        user.terms_accepted_at = now
        await create_task(session, user_id=1001, title="Напоминание", due_at=now)
    bot = AsyncMock()
    engine = create_db_engine(Settings())
    try:
        for _ in range(2):
            stop = asyncio.Event()
            async def one_tick(bot, factory):
                await reports.tick(bot, factory)
                stop.set()
            monkeypatch.setattr(scheduler, "tick", one_tick)
            await asyncio.wait_for(scheduler.run_scheduler(bot, sessions, engine, stop), timeout=5)
    finally:
        await engine.dispose()
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0] == 1001


@pytest.mark.asyncio
async def test_team_assignment_full_cycle_permissions_and_notifications(sessions):
    from core.models import Assignment, AssignmentStatus, Notification, TeamMember
    from core.services.teams import (
        create_team,
        join_team,
        create_assignment,
        transition_assignment,
        get_assignment,
    )
    from bot.notifications import send_notifications

    async with sessions.begin() as session:
        session.add(
            TermsVersion(
                version="teams-test",
                url_terms="https://example.org/t",
                url_privacy="https://example.org/p",
                is_current=True,
            )
        )
        await session.flush()
        for user_id in (1001, 1002, 1003):
            user = await upsert_user(
                session, telegram_id=user_id, first_name="Участник", username=None
            )
            user.terms_version = "teams-test"
            user.terms_accepted_at = datetime.now(UTC)
        team = await create_team(
            session, owner_id=1001, name="Проект", password="test-password"
        )
        number = team.id
    async with sessions.begin() as session:
        with pytest.raises(ValueError):
            await join_team(session, user_id=1002, team_id=number, password="wrong")
        await join_team(session, user_id=1002, team_id=number, password="test-password", first_name="Пётр")
        await join_team(session, user_id=1002, team_id=number, password="test-password", first_name="Пётр")
        assert await session.scalar(select(func.count()).select_from(TeamMember)) == 2
        item = await create_assignment(
            session,
            issuer_id=1001,
            assignee_id=1002,
            team_id=number,
            title="Сдать отчёт",
            creation_key="test",
        )
        item_id = item.id
        repeated = await create_assignment(
            session,
            issuer_id=1001,
            assignee_id=1002,
            team_id=number,
            title="Повтор",
            creation_key="test",
        )
        assert repeated.id == item_id
        with pytest.raises(ValueError):
            await get_assignment(session, user_id=1003, assignment_id=item_id)
        with pytest.raises(ValueError):
            await transition_assignment(
                session, user_id=1001, assignment_id=item_id, action="accepted"
            )
        await transition_assignment(
            session, user_id=1002, assignment_id=item_id, action="accepted"
        )
        await transition_assignment(
            session, user_id=1002, assignment_id=item_id, action="in_progress"
        )
        await transition_assignment(
            session,
            user_id=1002,
            assignment_id=item_id,
            action="submitted",
            note="Результат",
            message_id=1,
        )
        with pytest.raises(ValueError):
            await transition_assignment(
                session, user_id=1002, assignment_id=item_id, action="completed"
            )
        await transition_assignment(
            session,
            user_id=1001,
            assignment_id=item_id,
            action="revision",
            note="Добавь выводы",
            message_id=2,
        )
        await transition_assignment(
            session,
            user_id=1002,
            assignment_id=item_id,
            action="submitted",
            note="Исправлено",
            message_id=3,
        )
        await transition_assignment(
            session, user_id=1001, assignment_id=item_id, action="completed"
        )
        assert item.status == AssignmentStatus.COMPLETED
    bot = AsyncMock()
    await send_notifications(bot, sessions)
    sent = bot.send_message.await_count
    assert sent > 0
    await send_notifications(bot, sessions)
    assert bot.send_message.await_count == sent
    async with sessions.begin() as session:
        await delete_user(session, 1001)
        assert await session.scalar(select(func.count()).select_from(Assignment)) == 0
        assert await session.scalar(select(func.count()).select_from(Notification)) == 0


@pytest.mark.asyncio
async def test_team_menu_profiles_and_ai_assignment_deliver_immediately(sessions, monkeypatch):
    from aiogram import Bot, Dispatcher
    from aiogram.types import Update
    from bot.handlers import drafts, menu, start, tasks, teams
    from bot.terms_middleware import TermsMiddleware
    from core.models import Assignment, Team

    async with sessions.begin() as session:
        session.add(
            TermsVersion(
                version="team-menu",
                url_terms="https://example.org/t",
                url_privacy="https://example.org/p",
                is_current=True,
            )
        )
        await session.flush()
        for number in (1001, 1002):
            user = await upsert_user(
                session, telegram_id=number, first_name="Участник", username=None
            )
            user.terms_version = "team-menu"
            user.terms_accepted_at = datetime.now(UTC)
    transport = AsyncMock()
    redis = AsyncMock()
    redis.eval.return_value = 1
    ai = AsyncMock()
    monkeypatch.setattr(drafts, "parse_task", ai)
    from core.config import BotSettings
    from core.services.gemini import TaskDraft
    ai.return_value = TaskDraft(kind="task", title="Подготовить отчёт", short_title="Подготовить отчёт", due_at=None)
    monkeypatch.setattr(teams, "parse_task", ai)
    dispatcher = Dispatcher(session_factory=sessions, redis=redis, settings=BotSettings())
    dispatcher.message.outer_middleware(TermsMiddleware())
    dispatcher.callback_query.outer_middleware(TermsMiddleware())
    routers = (start.router, menu.router, teams.router, tasks.router, drafts.router)
    dispatcher.include_routers(*routers)

    async def send(bot, number, text, index):
        await dispatcher.feed_update(
            bot,
            Update(
                update_id=index,
                message={
                    "message_id": index,
                    "date": 1794981600,
                    "chat": {"id": number, "type": "private"},
                    "from": {"id": number, "is_bot": False, "first_name": "Участник"},
                    "text": text,
                },
            ),
        )

    try:
        async with Bot("123456:test") as bot:
            monkeypatch.setattr(bot.session, "make_request", transport)
            for index, text in enumerate(
                ("Создать команду", "Команда теста", "test-password", "Анна", "Иванова", "Менеджер"), 1
            ):
                await send(bot, 1001, text, index)
            async with sessions() as session:
                team = (await session.scalars(select(Team))).one()
            await send(bot, 1002, "Вступить в команду", 10)
            await send(bot, 1002, f"{team.id} test-password", 11)
            await send(bot, 1002, "Пётр", 12)
            await send(bot, 1002, "Петров", 13)
            await send(bot, 1002, "Инженер", 14)
            await send(bot, 1001, "Выдать поручение", 15)
            for index, action in enumerate(
                (
                    teams.TeamAction(team_id=team.id, action="assign"),
                    teams.TeamAction(team_id=team.id, action="recipient", user_id=1002),
                ),
                20,
            ):
                await dispatcher.feed_update(
                    bot,
                    Update(
                        update_id=index,
                        callback_query={
                            "id": str(index),
                            "from": {
                                "id": 1001,
                                "is_bot": False,
                                "first_name": "Участник",
                            },
                            "chat_instance": "test",
                            "data": action.pack(),
                            "message": {
                                "message_id": index,
                                "date": 1794981600,
                                "chat": {"id": 1001, "type": "private"},
                                "text": "Команда",
                            },
                        },
                    ),
                )
            await send(bot, 1001, "Подготовить отчёт", 30)
            ai.assert_awaited_once()
            assert any(getattr(call.args[1], "chat_id", None) == 1002 and "Подготовить отчёт" in str(getattr(call.args[1], "text", "")) for call in transport.await_args_list)
    finally:
        dispatcher.sub_routers.clear()
        for router in routers:
            router._parent_router = None
    async with sessions() as session:
        assignment = (await session.scalars(select(Assignment))).one()
        assert assignment.issuer_id == 1001 and assignment.assignee_id == 1002
        assert assignment.title == "Подготовить отчёт"


@pytest.mark.asyncio
async def test_notification_retries_after_transient_telegram_error(sessions):
    from datetime import timedelta
    from core.models import Notification
    from core.services.teams import create_assignment
    from bot.notifications import send_notifications

    async with sessions.begin() as session:
        session.add(TermsVersion(version="retry-team",url_terms="https://example.org/t",url_privacy="https://example.org/p",is_current=True))
        await session.flush()
        for number in (1001,1002):
            user=await upsert_user(session,telegram_id=number,first_name="Участник",username=None)
            user.terms_version="retry-team"; user.terms_accepted_at=datetime.now(UTC)
        await create_assignment(session,issuer_id=1001,assignee_id=1002,team_id=0,title="Задача")
    bot=AsyncMock(); bot.send_message.side_effect=[TimeoutError(),None]
    await send_notifications(bot,sessions)
    async with sessions.begin() as session:
        item=(await session.scalars(select(Notification))).one()
        assert item.delivered_at is None and item.attempts==1 and item.error_type=="TimeoutError"
        item.next_attempt_at=datetime.now(UTC)-timedelta(seconds=1)
    await send_notifications(bot,sessions)
    async with sessions() as session:
        item=(await session.scalars(select(Notification))).one()
        assert item.delivered_at is not None and item.attempts==2


@pytest.mark.asyncio
async def test_admin_auth_csrf_audit_and_html_escaping(sessions):
    import re
    import httpx
    from app.web import create_app
    from core.config import WebSettings
    from core.models import AdminAudit

    settings=WebSettings(_env_file=None,postgres_user="test",postgres_password="test",postgres_db="test",
        bot_token="123456:test",admin_password="test-admin-password")
    app=create_app(settings,sessions)
    async with sessions.begin() as session:
        await upsert_user(session,telegram_id=1001,first_name="<script>alert(1)</script>",username=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
        assert (await client.get("/admin")).status_code==401
        client.auth=httpx.BasicAuth("admin","test-admin-password")
        response=await client.get("/admin")
        assert response.status_code==200
        assert "<script>alert(1)</script>" not in response.text and "&lt;script&gt;" in response.text
        assert response.headers["x-frame-options"]=="DENY"
        token=re.search(r'name="csrf" value="([^"]+)"',response.text).group(1)
        action={"action":"block_user","target":"1001","value":"true"}
        assert (await client.post("/admin/action",data=action)).status_code==403
        assert (await client.post("/admin/action",data={**action,"csrf":token})).status_code==303
        async with sessions() as session:
            assert (await session.get(User,1001)).is_blocked
            assert await session.scalar(select(func.count()).select_from(AdminAudit))==1
        assert (await client.post("/admin/action",data={"csrf":token,"action":"setting","key":"report_template_morning","value":"{bad}"})).status_code==400
        assert (await client.post("/admin/action",data={"csrf":token,"action":"setting","key":"reminder_offsets","value":"60,0"})).status_code==303
        assert (await client.get("/admin?view=settings")).status_code==200
        for view in ("users", "tasks", "teams", "assignments", "requests", "audit", "logs"):
            assert (await client.get(f"/admin?view={view}")).status_code == 200
        assert (await client.get("/admin?view=logs&q=../../.env")).status_code==400


@pytest.mark.asyncio
async def test_webhook_rejects_invalid_secret_before_dispatching(sessions):
    import httpx
    from app.web import create_app
    from core.config import WebSettings

    settings=WebSettings(_env_file=None,postgres_user="test",postgres_password="test",postgres_db="test",
        bot_token="123456:test",webhook_secret="x"*32)
    app=create_app(settings,sessions)
    app.state.dispatcher=AsyncMock(); app.state.bot=AsyncMock()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test") as client:
        assert (await client.post("/telegram/webhook",json={"update_id":1})).status_code==403
        assert (await client.post("/telegram/webhook",headers={"X-Telegram-Bot-Api-Secret-Token":"x"*32},json={"update_id":1})).status_code==200
        app.state.dispatcher.feed_webhook_update.assert_awaited_once()
        assert (await client.post("/telegram/webhook",headers={"X-Telegram-Bot-Api-Secret-Token":"x"*32},content="bad json")).status_code==400


@pytest.mark.asyncio
async def test_report_templates_distinguish_plan_and_completed(sessions, monkeypatch):
    from datetime import timedelta
    from bot import reports
    from core.services.admin import save_setting

    now = datetime.now(UTC)
    async with sessions.begin() as session:
        session.add(TermsVersion(version="reports", url_terms="https://example.org/t", url_privacy="https://example.org/p", is_current=True))
        await session.flush()
        user = await upsert_user(session, telegram_id=1001, first_name="Test", username=None)
        user.terms_version = "reports"
        user.terms_accepted_at = now
        user.timezone = "UTC"
        user.morning_report_time = (now-timedelta(minutes=1)).time().replace(tzinfo=None)
        user.evening_report_time = user.morning_report_time
        session.add(Task(user_id=1001, title="active-today", due_at=now+timedelta(minutes=5)))
        done = Task(user_id=1001, title="done-today", status=TaskStatus.COMPLETED)
        session.add(done)
        await session.flush()
        session.add(TaskEvent(task_id=done.id, old_status=TaskStatus.NEW, new_status=TaskStatus.COMPLETED, created_at=now))
        await save_setting(session, "reminder_offsets", "0")
        await save_setting(session, "report_template_morning", "PLAN {tasks}")
        await save_setting(session, "report_template_evening", "DONE {completed} {tasks}")
    transport = AsyncMock()
    await reports.tick(transport, sessions)
    messages = [call.args[1] for call in transport.send_message.await_args_list]
    assert any("PLAN" in body and "active-today" in body and "done-today" not in body for body in messages)
    assert any("DONE 1" in body and "done-today" in body and "active-today" not in body for body in messages)
    count = transport.send_message.await_count
    await reports.tick(transport, sessions)
    assert transport.send_message.await_count == count


@pytest.mark.asyncio
async def test_admin_task_edit_delete_and_terms_reacceptance(sessions):
    import re
    import httpx
    from app.web import create_app
    from core.config import WebSettings
    from core.services.admin import publish_terms

    config = WebSettings(_env_file=None, postgres_user="test", postgres_password="test", postgres_db="test", bot_token="123456:test", admin_password="test-admin-password")
    async with sessions.begin() as session:
        await publish_terms(session, version="old", url_terms="https://example.org/t", url_privacy="https://example.org/p")
        await upsert_user(session, telegram_id=1001, first_name="Test", username=None)
        terms = (await session.scalars(select(TermsVersion))).one()
        assert await accept_current_terms(session, telegram_id=1001, terms_id=terms.id)
        task = Task(user_id=1001, title="original")
        session.add(task)
        await session.flush()
        number = task.id
    app = create_app(config, sessions)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", auth=("admin", "test-admin-password")) as client:
        page = await client.get("/admin?view=tasks")
        token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
        response = await client.post("/admin/action", data={"csrf": token, "action": "task_edit", "target": number, "title": "edited", "due_at": "2026-12-20T12:00"})
        assert response.status_code == 303
        async with sessions() as session:
            task = await session.get(Task, number)
            assert task.title == "edited" and task.due_at.hour == 12
        assert (await client.post("/admin/action", data={"csrf": token, "action": "delete_task", "target": number})).status_code == 400
        assert (await client.post("/admin/action", data={"csrf": token, "action": "delete_task", "target": number, "confirm": "yes"})).status_code == 303
        assert (await client.post("/admin/action", data={"csrf": token, "action": "terms", "version": "new", "url_terms": "https://example.org/t2", "url_privacy": "https://example.org/p2"})).status_code == 303
    async with sessions() as session:
        assert await session.get(Task, number) is None
        assert not await has_current_consent(session, 1001)


def test_menu_actions_have_handler_prompt_and_export_button():
    from bot.menu import ACTIONS, SECTIONS
    assert all(len(value) == 3 for value in ACTIONS.values())
    assert any("Скачать согласие" in row for row in SECTIONS["Профиль"][0])


@pytest.mark.asyncio
async def test_inline_recipient_and_link_enforce_shared_team(sessions, monkeypatch):
    from aiogram import Bot
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import InlineQuery, User as TelegramUser
    from bot.handlers import teams
    from core.services.teams import create_team, join_team

    async with sessions.begin() as session:
        session.add(TermsVersion(version="inline", url_terms="https://example.org/t", url_privacy="https://example.org/p", is_current=True))
        await session.flush()
        for number in (1001, 1002, 1003):
            user = await upsert_user(session, telegram_id=number, first_name=f"user{number}", username=None)
            user.terms_version = "inline"
            user.terms_accepted_at = datetime.now(UTC)
        team = await create_team(session, owner_id=1001, name="inline-team", password="password-test")
        await join_team(session, user_id=1002, team_id=team.id, password="password-test", first_name="user1002")
    transport = AsyncMock()
    async with Bot("123456:test") as bot:
        monkeypatch.setattr(bot.session, "make_request", transport)
        monkeypatch.setattr(bot, "me", AsyncMock(return_value=TelegramUser(id=123456, is_bot=True, first_name="Test", username="test_bot")))
        query = InlineQuery(id="query", from_user=TelegramUser(id=1001, is_bot=False, first_name="Test"), query="user1002", offset="").as_(bot)
        await teams.select_inline_recipient(query, sessions)
        results = transport.await_args.args[1].results
        assert len(results) == 1
        assert results[0].reply_markup.inline_keyboard[0][0].url.endswith(f"assign_{team.id}_1002")
    state = FSMContext(MemoryStorage(), StorageKey(bot_id=123456, chat_id=1001, user_id=1001))
    message = AsyncMock()
    choose = AsyncMock()
    monkeypatch.setattr(teams, "chosen_recipient", choose)
    assert await teams.open_assignment_link(message, state, sessions, 1001, f"assign_{team.id}_1003")
    choose.assert_not_awaited()
    assert await teams.open_assignment_link(message, state, sessions, 1001, f"assign_{team.id}_1002")
    choose.assert_awaited_once()


@pytest.mark.asyncio
async def test_runtime_deduplicates_concurrent_updates_and_retries_failures():
    import asyncio
    from types import SimpleNamespace
    from redis.asyncio import Redis
    from bot.runtime import DuplicateUpdateMiddleware
    from core.config import BotSettings

    config = BotSettings()
    redis = Redis(host=config.redis_host, port=config.redis_port)
    middleware = DuplicateUpdateMiddleware()
    number = int(uuid4().hex[:12], 16)
    event = SimpleNamespace(update_id=number)
    data = {"redis": redis, "bot": SimpleNamespace(id=987654321)}
    key = f"telegram_update:987654321:{number}"
    handler = AsyncMock(return_value="saved")
    try:
        await asyncio.gather(*(middleware(handler, event, data) for _ in range(10)))
        handler.assert_awaited_once()
        await redis.delete(key)
        handler.reset_mock()
        handler.side_effect = [RuntimeError("temporary"), "saved"]
        with pytest.raises(RuntimeError):
            await middleware(handler, event, data)
        assert not await redis.exists(key)
        assert await middleware(handler, event, data) == "saved"
        assert await redis.exists(key)
    finally:
        await redis.delete(key, key + ":lock")
        await redis.aclose()


@pytest.mark.asyncio
async def test_reply_task_picker_deletes_press_and_routes_to_owned_task(sessions, monkeypatch):
    import json
    from aiogram import Bot, Dispatcher
    from aiogram.types import Message, Update, User as TelegramUser, ReplyKeyboardMarkup
    from aiogram.methods import SendMessage, DeleteMessage, AnswerCallbackQuery
    from core.config import BotSettings
    from bot.handlers import menu, tasks, task_picker
    from bot.reply_navigation import ReplyInputMiddleware, ReplyRequestMiddleware, registry_key

    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Owner", username=None)
        await upsert_user(session, telegram_id=1002, first_name="Other", username=None)
        mine = Task(user_id=1001, title="Купить хлеб на ужин", short_title="Купить хлеб")
        session.add_all([mine, Task(user_id=1001, title="Закрытая задача", status=TaskStatus.COMPLETED), Task(user_id=1002, title="Чужая задача")])
    cache = {}
    redis = AsyncMock()
    async def get(key): return cache.get(key)
    async def put(key, value, **kwargs): cache[key] = value
    redis.get.side_effect = get
    redis.set.side_effect = put
    config = BotSettings(_env_file=None, postgres_user="x", postgres_password="x", postgres_db="x", bot_token="123456:test")
    dispatcher = Dispatcher(session_factory=sessions, settings=config, redis=redis)
    dispatcher.message.outer_middleware(ReplyInputMiddleware(dispatcher))
    routers = (menu.router, task_picker.router, tasks.router)
    dispatcher.include_routers(*routers)
    calls = []
    async def transport(bot, method, **kwargs):
        calls.append(method)
        if isinstance(method, SendMessage):
            return Message(message_id=len(calls)+100, date=datetime.now(UTC), chat={"id":method.chat_id,"type":"private"}, from_user=bot._me, text=method.text)
        return True
    try:
        async with Bot("123456:test") as bot:
            bot._me = TelegramUser(id=123456, is_bot=True, first_name="Bot")
            monkeypatch.setattr(bot.session, "make_request", transport)
            bot.session.middleware(ReplyRequestMiddleware(redis))
            async def press(text, index):
                await dispatcher.feed_update(bot, Update(update_id=index,message={"message_id":index,"date":1794981600,"chat":{"id":1001,"type":"private"},"from":{"id":1001,"is_bot":False,"first_name":"Owner"},"text":text}))
            await press("Карточка задачи",1)
            picker = next(call for call in calls if isinstance(call,SendMessage))
            assert isinstance(picker.reply_markup, ReplyKeyboardMarkup)
            labels = [button.text for row in picker.reply_markup.keyboard for button in row]
            assert "Купить хлеб" in labels and not any("Чужая" in item or "Закрытая" in item for item in labels)
            await press("Купить хлеб",2)
            assert any(isinstance(call,SendMessage) and "Купить хлеб на ужин" in call.text for call in calls)
            from bot.inline_markup import TaskInlineKeyboardMarkup
            card_method = next(call for call in reversed(calls) if isinstance(call,SendMessage) and "Купить хлеб на ужин" in call.text)
            assert isinstance(card_method.reply_markup,TaskInlineKeyboardMarkup)
            assert "keep_inline" not in card_method.reply_markup.model_dump()
            complete = next(button for row in card_method.reply_markup.inline_keyboard for button in row if button.text == "Выполнена")
            await dispatcher.feed_update(bot, Update(update_id=3,callback_query={"id":"inline-complete","from":{"id":1001,"is_bot":False,"first_name":"Owner"},"chat_instance":"test","data":complete.callback_data,"message":{"message_id":200,"date":1794981600,"chat":{"id":1001,"type":"private"},"text":card_method.text}}))
            assert sum(isinstance(call,DeleteMessage) for call in calls)==2
            assert any(isinstance(call,AnswerCallbackQuery) and call.callback_query_id=="inline-complete" for call in calls)
            assert not any(isinstance(call,SendMessage) and call.text=="Статус сохранён." for call in calls)
    finally:
        dispatcher.sub_routers.clear()
        for router in routers: router._parent_router=None
    async with sessions() as session:
        assert (await session.get(Task,mine.id)).status==TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_team_identity_required_surname_and_self_assignment(sessions):
    from core.models import TeamMember
    from core.services.teams import create_team, join_team, create_assignment, member_label
    async with sessions.begin() as session:
        for number in (1001,1002):
            await upsert_user(session,telegram_id=number,first_name="Telegram nickname",username="nickname")
        team=await create_team(session,owner_id=1001,name="Team",password="password-test")
        with pytest.raises(ValueError,match="имя"):
            await join_team(session,user_id=1002,team_id=team.id,password="password-test")
        assert await session.get(TeamMember,(team.id,1002)) is None
        team.require_last_name=True
        with pytest.raises(ValueError,match="фамилия"):
            await join_team(session,user_id=1002,team_id=team.id,password="password-test",first_name="Пётр")
        await join_team(session,user_id=1002,team_id=team.id,password="password-test",first_name="Пётр",last_name="Иванов",position="Инженер")
        member=await session.get(TeamMember,(team.id,1002))
        assert member_label(member)=="Пётр Иванов · Инженер"
        with pytest.raises(ValueError,match="другого"):
            await create_assignment(session,issuer_id=1001,assignee_id=1001,team_id=team.id,title="Self")


@pytest.mark.asyncio
async def test_assignment_discussion_is_sent_immediately_with_real_names(sessions, monkeypatch):
    from aiogram import Bot
    from aiogram.types import Message
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from core.models import TeamMember, Notification
    from core.services.teams import create_team, join_team, create_assignment
    from bot.handlers import teams
    from bot.notifications import send_notifications
    async with sessions.begin() as session:
        session.add(TermsVersion(version="discussion",url_terms="https://example.org/t",url_privacy="https://example.org/p",is_current=True))
        await session.flush()
        for number in (1001,1002):
            user=await upsert_user(session,telegram_id=number,first_name="TG Nick",username=None)
            user.terms_version="discussion";user.terms_accepted_at=datetime.now(UTC)
        team=await create_team(session,owner_id=1001,name="Project",password="password-test")
        await session.flush()
        owner=await session.get(TeamMember,(team.id,1001))
        owner.first_name="Анна";owner.last_name="Иванова";owner.position="Руководитель"
        await join_team(session,user_id=1002,team_id=team.id,password="password-test",first_name="Пётр",last_name="Петров",position="Инженер")
        item=await create_assignment(session,issuer_id=1001,assignee_id=1002,team_id=team.id,title="Отчёт")
    state=FSMContext(MemoryStorage(),StorageKey(bot_id=123456,chat_id=1001,user_id=1001))
    await state.update_data(note_assignment=item.id,note_action="message")
    transport=AsyncMock()
    async with Bot("123456:test") as bot:
        monkeypatch.setattr(bot.session,"make_request",transport)
        message=Message(message_id=55,date=datetime.now(UTC),chat={"id":1001,"type":"private"},from_user={"id":1001,"is_bot":False,"first_name":"TG Nick"},text="Нужны ещё выводы").as_(bot)
        await teams.assignment_note(message,state,sessions)
    outbound=[call.args[1] for call in transport.await_args_list if hasattr(call.args[1],"text")]
    assert any(call.chat_id==1002 and "Нужны ещё выводы" in call.text for call in outbound)
    card=next(call.text for call in outbound if call.chat_id==1001 and "Заказчик:" in call.text)
    assert "Анна Иванова · Руководитель" in card and "Пётр Петров · Инженер" in card
    assert "Заказчик: 1001" not in card and "TG Nick" not in card
    async with sessions() as session:
        assert not await session.scalar(select(Notification.id).where(Notification.delivered_at.is_(None)))


@pytest.mark.asyncio
async def test_admin_prefix_search_members_and_save_keeps_section(sessions):
    import httpx
    from app.web import create_app, csrf_token
    from core.config import WebSettings
    from core.services.teams import create_team, join_team
    config=WebSettings(_env_file=None,postgres_user="test",postgres_password="test",postgres_db="test",bot_token="123456:test",admin_password="test-admin-password")
    async with sessions.begin() as session:
        for number in (12301,12302,45601):
            await upsert_user(session,telegram_id=number,first_name=f"person{number}",username=None)
        team=await create_team(session,owner_id=12301,name="Web team",password="password-test")
        await join_team(session,user_id=12302,team_id=team.id,password="password-test",first_name="Пётр",last_name="Петров")
    app=create_app(config,sessions)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://test",auth=("admin","test-admin-password")) as client:
        response=await client.get("/admin?view=users&field=id&q=123")
        assert "person12301" in response.text and "person12302" in response.text and "person45601" not in response.text
        assert 'id="results"' in response.text and '/admin.js' in response.text
        assert (await client.get('/admin.js')).status_code==200
        response=await client.get('/admin?view=teams')
        assert 'Открыть участников' in response.text and 'Удалить все данные' not in response.text
        response=await client.get(f'/admin?view=members&team_id={team.id}')
        assert "Пётр Петров" in response.text
        fields={"csrf":csrf_token(config),"action":"member_position","target":"12302","team_id":str(team.id),"position":"Инженер","return_to":f"/admin?view=members&team_id={team.id}"}
        response=await client.post('/admin/action',data=fields)
        assert response.status_code==303 and 'view=members' in response.headers['location']
        response=await client.post('/admin/action',data=fields,headers={'X-Requested-With':'fetch'})
        assert response.status_code==200 and response.json()['notice']=='Изменения сохранены'


@pytest.mark.asyncio
async def test_ai_content_retention_and_generated_task_labels(sessions,monkeypatch):
    from datetime import timedelta
    from core.models import LlmRequest
    from core.config import BotSettings
    from core.services.llm_requests import record_parse_result
    from core.services import task_labels
    config=BotSettings(_env_file=None,postgres_user="x",postgres_password="x",postgres_db="x",bot_token="123456:test",gemini_api_key="test-key")
    async with sessions.begin() as session:
        await upsert_user(session,telegram_id=1001,first_name="Test",username=None)
        session.add(LlmRequest(user_id=1001,model="test",input_kind="text",status="success",duration_ms=0,created_at=datetime.now(UTC)-timedelta(days=8)))
        task=Task(user_id=1001,title="Надо сходить за хлебом в магазин")
        session.add(task)
    await record_parse_result(sessions,config,user_id=1001,from_voice=False,duration_ms=1,request_text="Текст запроса",result_text="Ответ")
    async with sessions() as session:
        rows=list(await session.scalars(select(LlmRequest)))
        assert len(rows)==1 and rows[0].request_text=="Текст запроса" and rows[0].result_text=="Ответ"
    ai=AsyncMock(return_value='{"labels":[{"id":'+str(task.id)+',"short_title":"Купить хлеб"}]}')
    monkeypatch.setattr(task_labels,"generate_json",ai)
    await task_labels.ensure_labels(config,sessions,1001,[task])
    assert task.short_title=="Купить хлеб"
    await task_labels.ensure_labels(config,sessions,1001,[task])
    ai.assert_awaited_once()
    async with sessions() as session:
        assert (await session.get(Task,task.id)).short_title=="Купить хлеб"


@pytest.mark.asyncio
async def test_team_recipient_names_and_admin_only_position_settings(sessions,monkeypatch):
    from aiogram import Bot
    from aiogram.types import CallbackQuery,Message
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from core.models import TeamMember
    from core.services.teams import create_team,join_team
    from bot.handlers import teams
    async with sessions.begin() as session:
        for number in (1001,1002):
            await upsert_user(session,telegram_id=number,first_name="Nickname",username=None)
        team=await create_team(session,owner_id=1001,name="Team",password="password-test")
        await session.flush()
        owner=await session.get(TeamMember,(team.id,1001))
        owner.first_name="Анна";owner.last_name="Иванова"
        await join_team(session,user_id=1002,team_id=team.id,password="password-test",first_name="Пётр",last_name="Петров",position="Инженер")
    message=AsyncMock()
    await teams.recipients(message,sessions,1001,team.id)
    labels=[button.text for row in message.answer.await_args.kwargs['reply_markup'].inline_keyboard for button in row]
    assert labels==["Пётр Петров · Инженер"]
    state=FSMContext(MemoryStorage(),StorageKey(bot_id=123456,chat_id=1001,user_id=1001))
    transport=AsyncMock()
    async with Bot('123456:test') as bot:
        monkeypatch.setattr(bot.session,'make_request',transport)
        def callback(user_id):
            msg=Message(message_id=1,date=datetime.now(UTC),chat={'id':user_id,'type':'private'},text='Team').as_(bot)
            return CallbackQuery(id='test',from_user={'id':user_id,'is_bot':False,'first_name':'Nickname'},chat_instance='test',message=msg,data='test').as_(bot)
        await teams.team_action(callback(1002),teams.TeamAction(team_id=team.id,action='position',user_id=1001),state,sessions)
        assert await state.get_state() is None
        await teams.team_action(callback(1001),teams.TeamAction(team_id=team.id,action='surname'),state,sessions)
        async with sessions() as session:
            from core.models import Team
            assert (await session.get(Team,team.id)).require_last_name
        await teams.team_action(callback(1001),teams.TeamAction(team_id=team.id,action='position',user_id=1002),state,sessions)
        assert await state.get_state()=='teams:position'
        msg=Message(message_id=2,date=datetime.now(UTC),chat={'id':1001,'type':'private'},from_user={'id':1001,'is_bot':False,'first_name':'Nickname'},text='Главный инженер').as_(bot)
        await teams.team_value(msg,state,sessions,AsyncMock(),None)
    async with sessions() as session:
        assert (await session.get(TeamMember,(team.id,1002))).position=='Главный инженер'


@pytest.mark.asyncio
async def test_russian_search_preserves_literals_in_c_locale(sessions):
    from sqlalchemy import literal
    from core.services.text_search import contains_text

    async with sessions() as session:
        title = literal("Ёлка_100%").collate("C")
        assert await session.scalar(select(contains_text(title, "ёлКА_100%")))
        assert not await session.scalar(select(contains_text(title, "ёлка%100")))
