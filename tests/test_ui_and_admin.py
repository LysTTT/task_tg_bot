from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from sqlalchemy import func, select

from test_users import sessions
from core.models import (
    Assignment,
    AssignmentStatus,
    Notification,
    Task,
    TaskStatus,
    Team,
    TeamMember,
    TermsVersion,
    User,
)
from core.services.teams import (
    create_team,
    join_team,
    create_assignment,
    assignment_message,
)
from core.services.users import upsert_user


async def seed_team(sessions):
    async with sessions.begin() as session:
        session.add(
            TermsVersion(
                version="ui-test",
                url_terms="https://example.org/t",
                url_privacy="https://example.org/p",
                is_current=True,
            )
        )
        await session.flush()
        for number in (1001, 1002):
            user = await upsert_user(
                session,
                telegram_id=number,
                first_name="Telegram name",
                username=f"tg{number}",
            )
            user.terms_version = "ui-test"
            user.terms_accepted_at = datetime.now(UTC)
        team = await create_team(
            session, owner_id=1001, name="Project", password="password-test"
        )
        await session.flush()
        member = await session.get(TeamMember, (team.id, 1001))
        member.first_name = "Анна"
        member.last_name = "Иванова"
        member.position = "Руководитель"
        await join_team(
            session,
            user_id=1002,
            team_id=team.id,
            password="password-test",
            first_name="Пётр",
            last_name="Петров",
            position="Инженер",
        )
        return team.id


@pytest.mark.asyncio
async def test_personal_draft_only_in_main_menu_and_both_cards_stay_inline(monkeypatch):
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import InlineKeyboardMarkup
    from pydantic import SecretStr
    from bot.handlers import drafts, tasks
    from bot.inline_markup import TaskInlineKeyboardMarkup
    from bot.menu import keyboard
    from bot.reply_navigation import ReplyRequestMiddleware

    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=123456, chat_id=1001, user_id=1001)
    )
    prepare = AsyncMock()
    monkeypatch.setattr(drafts, "prepare_draft", prepare)
    settings = SimpleNamespace(gemini_api_key=SecretStr("test"))
    message = AsyncMock()
    message.text = "Купить хлеб"
    message.from_user.id = 1001
    await state.update_data(menu_section="Задачи")
    await drafts.draft_text(message, settings, state, None)
    prepare.assert_not_awaited()
    await state.update_data(menu_section="Главное меню")
    await drafts.draft_text(message, settings, state, None)
    prepare.assert_awaited_once()
    labels = [button.text for row in keyboard().keyboard for button in row]
    assert "Новая задача" not in labels
    from aiogram.methods import SendMessage

    middleware = ReplyRequestMiddleware(AsyncMock())
    bot = SimpleNamespace(id=123456)
    for markup in (
        drafts.buttons("save_ai", "nonce", "Сохранить"),
        tasks.keyboard(Task(id=12, title="Хлеб", status=TaskStatus.NEW)),
    ):
        assert isinstance(markup, TaskInlineKeyboardMarkup)
        transport = AsyncMock()
        await middleware(
            transport, bot, SendMessage(chat_id=1001, text="Card", reply_markup=markup)
        )
        forwarded = transport.await_args.args[1].reply_markup
        assert isinstance(forwarded, InlineKeyboardMarkup)
        assert "keep_inline" not in forwarded.model_dump()


@pytest.mark.asyncio
async def test_task_list_buttons_use_two_keywords(sessions):
    from aiogram.filters import CommandObject
    from bot.handlers.tasks import list_tasks, TaskNavigation

    async with sessions.begin() as session:
        await upsert_user(session, telegram_id=1001, first_name="Test", username=None)
        session.add_all(
            [
                Task(
                    user_id=1001,
                    title="Нужно подготовить большой финансовый отчёт",
                    short_title="Финансовый отчёт",
                ),
                Task(
                    user_id=1001,
                    title="Купить продукты для ужина",
                    short_title="Купить продукты",
                ),
            ]
        )
    message = AsyncMock()
    message.from_user.id = 1001
    await list_tasks(message, CommandObject(command="all"), sessions)
    buttons = [
        row[0]
        for row in message.answer.await_args.kwargs["reply_markup"].inline_keyboard
    ]
    assert {button.text for button in buttons} == {
        "Финансовый отчёт",
        "Купить продукты",
    }
    assert all(
        len(button.text.split()) == 2 and not button.text.startswith("Открыть")
        for button in buttons
    )
    assert all(
        TaskNavigation.unpack(button.callback_data).number > 0 for button in buttons
    )


@pytest.mark.asyncio
async def test_admin_member_list_opens_selected_member_actions(sessions, monkeypatch):
    from aiogram import Bot
    from aiogram.fsm.context import FSMContext
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import CallbackQuery, Message
    from bot.handlers import teams

    team_id = await seed_team(sessions)
    state = FSMContext(
        MemoryStorage(), StorageKey(bot_id=123456, chat_id=1001, user_id=1001)
    )
    transport = AsyncMock()
    async with Bot("123456:test") as bot:
        monkeypatch.setattr(bot.session, "make_request", transport)

        def callback(user_id):
            message = Message(
                message_id=1,
                date=datetime.now(UTC),
                chat={"id": user_id, "type": "private"},
                text="Team",
            ).as_(bot)
            return CallbackQuery(
                id="test",
                from_user={"id": user_id, "is_bot": False, "first_name": "TG"},
                chat_instance="test",
                message=message,
                data="test",
            ).as_(bot)

        await teams.team_action(
            callback(1001),
            teams.TeamAction(team_id=team_id, action="members", user_id=1),
            state,
            sessions,
        )
        listing = transport.await_args.args[1]
        buttons = [
            button for row in listing.reply_markup.inline_keyboard for button in row
        ]
        assert {button.text for button in buttons} == {
            "Анна Иванова · Руководитель",
            "Пётр Петров · Инженер",
        }
        assert all(
            teams.TeamAction.unpack(button.callback_data).action == "member_show"
            for button in buttons
        )
        await teams.team_action(
            callback(1001),
            teams.TeamAction(team_id=team_id, action="member_show", user_id=1002),
            state,
            sessions,
        )
        selected = transport.await_args.args[1]
        actions = {
            button.text
            for row in selected.reply_markup.inline_keyboard
            for button in row
        }
        assert {
            "Изменить данные",
            "Изменить должность",
            "Назначить администратором",
            "Удалить участника",
        } <= actions
        await teams.team_action(
            callback(1002),
            teams.TeamAction(team_id=team_id, action="members", user_id=1),
            state,
            sessions,
        )
        assert transport.await_args.args[1].reply_markup is None
        await teams.team_action(
            callback(1001),
            teams.TeamAction(team_id=team_id, action="member_edit", user_id=1002),
            state,
            sessions,
        )
        for value in ("Павел", "Сидоров", "Аналитик"):
            await teams.profile_value(
                callback(1001).message, state, sessions, 1001, value
            )
    async with sessions() as session:
        member = await session.get(TeamMember, (team_id, 1002))
        assert (member.first_name, member.last_name, member.position) == (
            "Павел",
            "Сидоров",
            "Аналитик",
        )
        assert (await session.get(User, 1002)).first_name == "Telegram name"


@pytest.mark.asyncio
async def test_assignment_notice_is_full_card_and_read_is_silent(sessions, monkeypatch):
    from aiogram import Bot
    from aiogram.types import Message
    from bot.notifications import send_notifications
    from bot.handlers.teams import assignment_card

    team_id = await seed_team(sessions)
    async with sessions.begin() as session:
        item = await create_assignment(
            session,
            issuer_id=1001,
            assignee_id=1002,
            team_id=team_id,
            title="Подготовить отчёт",
            due_at=datetime(2027, 1, 3, 12, 0, tzinfo=UTC),
        )
    transport = AsyncMock()
    async with Bot("123456:test") as bot:
        monkeypatch.setattr(bot.session, "make_request", transport)
        await send_notifications(bot, sessions)
        notice = transport.await_args.args[1]
        assert notice.chat_id == 1002
        assert all(
            text in notice.text
            for text in (
                "Подготовить отчёт",
                "Заказчик: Анна Иванова · Руководитель",
                "Исполнитель: Пётр Петров · Инженер",
                "Срок: 03.01.2027 15:00",
            )
        )
        assert {"Принять", "Отклонить"} <= {
            button.text for row in notice.reply_markup.inline_keyboard for button in row
        }
        transport.reset_mock()
        message = Message(
            message_id=1,
            date=datetime.now(UTC),
            chat={"id": 1002, "type": "private"},
            text="Card",
        ).as_(bot)
        await assignment_card(message, sessions, 1002, item.id)
        assert not any(
            getattr(call.args[1], "chat_id", None) == 1001
            for call in transport.await_args_list
        )
    async with sessions() as session:
        assert (await session.get(Assignment, item.id)).status == AssignmentStatus.READ
        assert await session.scalar(select(func.count()).select_from(Notification)) == 1
    async with sessions.begin() as session:
        await assignment_message(
            session,
            user_id=1002,
            assignment_id=item.id,
            body="Отчёт готов",
            message_id=44,
        )
    async with sessions() as session:
        message = await session.scalar(
            select(Notification).where(Notification.delivered_at.is_(None))
        )
        assert (
            message.body
            == f"Подготовить отчёт\nПоручение №{item.id}\nПётр Петров · Инженер\n-------\nОтчёт готов"
        )
        assert "Срок:" not in message.body


@pytest.mark.asyncio
async def test_admin_can_edit_business_data_but_not_telegram_identity(sessions):
    import httpx
    from app.web import create_app, csrf_token
    from core.config import WebSettings
    from core.models import Recurrence, AdminAudit
    from core.services.teams import PASSWORDS

    team_id = await seed_team(sessions)
    config = WebSettings(
        _env_file=None,
        postgres_user="test",
        postgres_password="test",
        postgres_db="test",
        bot_token="123456:test",
        admin_password="test-admin-password",
    )
    app = create_app(config, sessions)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        auth=("admin", "test-admin-password"),
    ) as client:

        async def action(operation, target, **values):
            return await client.post(
                "/admin/action",
                data={
                    "csrf": csrf_token(config),
                    "action": operation,
                    "target": str(target),
                    **values,
                },
                headers={"X-Requested-With": "fetch"},
            )

        response = await action(
            "user_edit",
            1001,
            timezone="Asia/Novosibirsk",
            morning_report_time="08:15",
            evening_report_time="21:30",
        )
        assert response.status_code == 200, response.text
        for forbidden, value in (
            ("telegram_id", "999"),
            ("first_name", "changed"),
            ("username", "changed"),
        ):
            assert (
                await action("user_edit", 1001, **{forbidden: value})
            ).status_code == 400
        assert (
            await action("user_edit", 1001, timezone="Invalid/Timezone")
        ).status_code == 400
        response = await action(
            "team_edit",
            team_id,
            name="Renamed",
            owner_id="1002",
            password="new-team-password",
            require_last_name="yes",
        )
        assert response.status_code == 200, response.text
        response = await action(
            "member_edit",
            1001,
            team_id=str(team_id),
            first_name="Мария",
            last_name="Петрова",
            position="Аналитик",
            role="member",
        )
        assert response.status_code == 200, response.text
        assert (
            await action(
                "member_edit",
                1002,
                team_id=str(team_id),
                first_name="Пётр",
                last_name="Петров",
                role="member",
            )
        ).status_code == 400
        async with sessions.begin() as session:
            task = Task(user_id=1001, title="Task")
            session.add(task)
        response = await action(
            "task_edit",
            task.id,
            title="Отчёт",
            short_title="Годовой отчёт",
            user_id="1002",
            due_at="2027-01-03T12:00",
            status="in_progress",
            recurrence="daily",
            recurrence_day="3",
            recurrence_time="15:00",
        )
        assert response.status_code == 200, response.text
        async with sessions.begin() as session:
            item = await create_assignment(
                session,
                issuer_id=1001,
                assignee_id=1002,
                team_id=team_id,
                title="Old assignment",
            )
        response = await action(
            "assignment_edit",
            item.id,
            title="Новый отчёт",
            team_id=str(team_id),
            issuer_id="1002",
            assignee_id="1001",
            task_id=str(task.id),
            due_at="2027-01-03T14:00",
            status="completed",
        )
        assert response.status_code == 200, response.text
        assert (
            await action("task_edit", task.id, title="Wrong owner", user_id="1001")
        ).status_code == 400
        for view in (
            "users",
            "tasks",
            "teams",
            "assignments",
            f"members&team_id={team_id}",
        ):
            response = await client.get("/admin?view=" + view)
            assert response.status_code == 200
        async with sessions() as session:
            user = await session.get(User, 1001)
            assert (
                user.telegram_id == 1001
                and user.first_name == "Telegram name"
                and user.username == "tg1001"
            )
            assert (
                user.timezone == "Asia/Novosibirsk"
                and user.morning_report_time.hour == 8
            )
            team = await session.get(Team, team_id)
            assert (
                team.owner_id == 1002
                and team.name == "Renamed"
                and team.require_last_name
            )
            assert PASSWORDS.verify(team.password_hash, "new-team-password")
            current = await session.get(Task, task.id)
            assert (
                current.status == TaskStatus.COMPLETED
                and current.recurrence == Recurrence.DAILY
                and current.short_title == "Годовой отчёт"
            )
            assignment = await session.get(Assignment, item.id)
            assert (
                assignment.issuer_id == 1002
                and assignment.assignee_id == 1001
                and assignment.status == AssignmentStatus.COMPLETED
            )
            assert (
                await session.scalar(select(func.count()).select_from(AdminAudit)) >= 5
            )
        assert (await action("delete_team", team_id)).status_code == 400
        assert (await action("delete_team", team_id, confirm="yes")).status_code == 200
        async with sessions() as session:
            assert await session.get(Team, team_id) is None
            assert await session.get(Assignment, item.id) is None
            assert await session.get(User, 1001) is not None


@pytest.mark.asyncio
async def test_edit_keeps_pending_discussion_and_replaces_cards(sessions):
    from core.services.admin_edit import edit_assignment

    team_id = await seed_team(sessions)
    async with sessions.begin() as session:
        item = await create_assignment(
            session, issuer_id=1001, assignee_id=1002, team_id=team_id, title="Отчёт"
        )
        await assignment_message(
            session, user_id=1002, assignment_id=item.id, body="Вопрос", message_id=7
        )
        await edit_assignment(session, item.id, {"title": "Отчёт за май"})
        notices = (await session.scalars(select(Notification))).all()
        assert [n.user_id for n in notices if "Вопрос" in n.body] == [1001]
        assert sorted(n.user_id for n in notices if "Отчёт за май" in n.body) == [1001, 1002]


@pytest.mark.asyncio
@pytest.mark.parametrize("leave", [False, True])
async def test_cancel_removes_pending_assignment_card(sessions, leave):
    from core.services.teams import manage_member, transition_assignment

    team_id = await seed_team(sessions)
    async with sessions.begin() as session:
        item = await create_assignment(
            session, issuer_id=1001, assignee_id=1002, team_id=team_id, title="Отчёт"
        )
        if leave:
            await manage_member(
                session, actor_id=1002, user_id=1002, team_id=team_id, action="leave"
            )
        else:
            await transition_assignment(
                session, user_id=1001, assignment_id=item.id, action="cancelled"
            )
        notice = (await session.scalars(select(Notification))).one()
        assert "отменено" in notice.body.lower()


@pytest.mark.asyncio
async def test_blocked_profile_cannot_receive_notifications_or_use_commands(sessions):
    from bot.notifications import send_notifications
    from bot.terms_middleware import TermsMiddleware

    team_id = await seed_team(sessions)
    async with sessions.begin() as session:
        await create_assignment(
            session, issuer_id=1001, assignee_id=1002, team_id=team_id, title="Отчёт"
        )
        (await session.get(User, 1002)).is_blocked = True
    bot = AsyncMock()
    await send_notifications(bot, sessions)
    bot.send_message.assert_not_awaited()
    from aiogram.types import Message
    message = Message(
        message_id=1, date=datetime.now(UTC), text="/tasks",
        chat={"id": 1002, "type": "private"},
        from_user={"id": 1002, "is_bot": False, "first_name": "Пётр"},
    ).as_(bot)
    handler = AsyncMock()
    await TermsMiddleware()(handler, message, {"session_factory": sessions, "bot": bot})
    handler.assert_not_awaited()
    assert "заблокирован" in bot.await_args.args[0].text.lower()
    async with sessions.begin() as session:
        (await session.get(User, 1002)).is_blocked = False
    await send_notifications(bot, sessions)
    bot.send_message.assert_awaited_once()
    await TermsMiddleware()(handler, message, {"session_factory": sessions, "bot": bot})
    handler.assert_awaited_once()
