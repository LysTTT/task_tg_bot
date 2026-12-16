import asyncio
from datetime import UTC, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.filters.callback_data import CallbackData
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from sqlalchemy import or_, select

from bot.menu import TEAM_BUTTONS, keyboard
from bot.notifications import send_notifications
from bot.assignment_views import assignment_keyboard
from core.config import BotSettings
from core.services.gemini import parse_task
from core.services.llm_requests import record_parse_result
from aiohttp import ClientError
from time import perf_counter
from core.models import (
    Assignment,
    AssignmentEvent,
    AssignmentMessage,
    AssignmentStatus,
    Notification,
    Team,
    TeamMember,
    User,
)
from core.services.teams import (
    CLOSED,
    LABELS,
    PASSWORDS,
    assignment_message,
    create_assignment,
    create_team,
    get_assignment,
    join_team,
    manage_member,
    membership,
    transition_assignment,
    identity,
    member_label,
    participant_label,
    assignment_text,
    discussion_text,
    verify_team_password,
)

router = Router()
router.message.filter(F.chat.type == "private", F.from_user)
router.callback_query.filter(F.message.chat.type == "private")


class TeamAction(CallbackData, prefix="team"):
    team_id: int
    action: str
    user_id: int = 0


class AssignmentAction(CallbackData, prefix="assignment"):
    assignment_id: int
    action: str
    page: int = 1


class AssignmentPage(CallbackData, prefix="assign_page"):
    mode: str
    team_id: int = 0
    page: int = 1


def markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def team_button(label, team_id, action, user_id=0):
    return InlineKeyboardButton(
        text=label,
        callback_data=TeamAction(
            team_id=team_id, action=action, user_id=user_id
        ).pack(),
    )


def assignment_button(label, item_id, action, page=1):
    return InlineKeyboardButton(
        text=label,
        callback_data=AssignmentAction(
            assignment_id=item_id, action=action, page=page
        ).pack(),
    )


async def prompt(message, state, step, text, **values):
    await state.update_data(**values, ai_input=None)
    await state.set_state("teams:" + step)
    await message.answer(text, reply_markup=keyboard("Команды"))


def positive_id(value, maximum=2**63):
    number = int(value)
    if not 0 < number < maximum:
        raise ValueError("Неверный номер.")
    return number


async def team_list(message, sessions, user_id, *, choose=False, page=1):
    async with sessions() as session:
        teams = (
            await session.scalars(
                select(Team)
                .join(TeamMember, TeamMember.team_id == Team.id)
                .where(TeamMember.user_id == user_id)
                .order_by(Team.id)
                .offset((page - 1) * 10)
                .limit(11)
            )
        ).all()
    rows = [
        [
            team_button(
                f"{team.id} · {team.name[:50]}", team.id, "assign" if choose else "show"
            )
        ]
        for team in teams[:10]
    ]

    if len(teams) > 10:
        rows.append(
            [team_button("Дальше", 0, "pick_teams" if choose else "list", page + 1)]
        )
    if page > 1:
        rows.append(
            [team_button("Назад", 0, "pick_teams" if choose else "list", page - 1)]
        )
    await message.answer(
        "Выбери команду." if teams or choose else "Ты пока не состоишь в командах.",
        reply_markup=markup(rows) if rows else None,
    )


async def recipients(message, sessions, user_id, team_id, page=1):
    if not 1 <= page <= 1000000:
        raise ValueError("Неверная страница.")
    async with sessions() as session:
        await membership(session, user_id, team_id)
        users = (
            await session.scalars(
                select(TeamMember)
                .where(
                    TeamMember.team_id == team_id,
                    TeamMember.user_id != user_id,
                    TeamMember.first_name.is_not(None),
                )
                .order_by(TeamMember.first_name, TeamMember.user_id)
                .offset((page - 1) * 10)
                .limit(11)
            )
        ).all()
    rows = [
        [team_button(member_label(member)[:100], team_id, "recipient", member.user_id)]
        for member in users[:10]
    ]
    if len(users) > 10:
        rows.append([team_button("Дальше", team_id, "recipients", page + 1)])
    if page > 1:
        rows.append([team_button("Назад", team_id, "recipients", page - 1)])
    await message.answer(
        (
            "Выбери исполнителя."
            if users
            else "Нет других участников с заполненным именем. Попроси участников открыть команду и заполнить профиль."
        ),
        reply_markup=markup(rows) if rows else keyboard("Команды"),
    )


@router.message(F.text.in_(TEAM_BUTTONS))
@router.message(Command("team", "assign", "inbox", "team_tasks"))
async def team_menu(
    message: Message,
    state: FSMContext,
    session_factory,
    command: CommandObject | None = None,
    settings: BotSettings | None = None,
):
    action = (
        TEAM_BUTTONS[message.text][0]
        if command is None
        else {
            "team": "list",
            "assign": "assign",
            "inbox": "inbox",
            "team_tasks": "issued",
        }[command.command]
    )
    await state.set_state(None)
    await state.update_data(delegated_task=None, assignment_key=uuid4().hex)
    if action == "create":
        await prompt(message, state, "name", "Напиши название команды до 100 символов.")
    elif action == "join":
        await prompt(
            message, state, "join", "Напиши номер команды и пароль через пробел."
        )
    elif action == "delegate":
        from bot.handlers.task_picker import open_task_picker

        await open_task_picker(
            message,
            session_factory,
            message.from_user.id,
            "delegate",
            settings=settings,
        )
    elif action in ("list", "assign"):
        await team_list(
            message, session_factory, message.from_user.id, choose=action == "assign"
        )
    else:
        await assignment_list(
            message, session_factory, message.from_user.id, action, 0, 1
        )


@router.callback_query(TeamAction.filter())
async def team_action(
    callback: CallbackQuery,
    callback_data: TeamAction,
    state: FSMContext,
    session_factory,
):
    data = callback_data
    if (
        not isinstance(callback.message, Message)
        or not 0 <= data.team_id < 2**31
        or not 0 <= data.user_id < 2**63
    ):
        await callback.answer("Действие недоступно.", show_alert=True)
        return
    await callback.answer()
    try:
        if data.action in ("list", "pick_teams"):
            if not 1 <= data.user_id <= 1000000:
                raise ValueError("Неверная страница.")
            await team_list(
                callback.message,
                session_factory,
                callback.from_user.id,
                choose=data.action == "pick_teams",
                page=data.user_id,
            )
            return
        if data.team_id:
            async with session_factory() as session:
                current_team = await session.get(Team, data.team_id)
                current_member = await membership(
                    session, callback.from_user.id, data.team_id
                )
                needs_profile = not current_member.first_name or (
                    current_team.require_last_name and not current_member.last_name
                )
            if needs_profile or data.action == "profile":
                await state.update_data(
                    profile_mode="edit",
                    profile_team=data.team_id,
                    profile_required_surname=current_team.require_last_name,
                )
                await profile_prompt(callback.message, state, "first")
                return
        if data.action in ("assign", "recipients"):
            if data.action == "assign":
                await state.update_data(assignment_key=uuid4().hex)
            if data.team_id == 0:
                await prompt(
                    callback.message,
                    state,
                    "recipient",
                    "Напиши Telegram ID исполнителя, который уже открыл бота.",
                    assignment_team=0,
                )
            else:
                await recipients(
                    callback.message,
                    session_factory,
                    callback.from_user.id,
                    data.team_id,
                    data.user_id or 1,
                )
            return
        if data.action == "recipient":
            async with session_factory() as session:
                await membership(session, callback.from_user.id, data.team_id)
                await membership(session, data.user_id, data.team_id)
            await chosen_recipient(
                callback.message,
                state,
                session_factory,
                callback.from_user.id,
                data.team_id,
                data.user_id,
            )
            return
        async with session_factory.begin() as session:
            team = await session.get(Team, data.team_id, with_for_update=True)
            if team is None or team.id == 0:
                raise ValueError("Команда не найдена.")
            member = await membership(session, callback.from_user.id, team.id)
            if data.action == "delete_yes":
                if team.owner_id != callback.from_user.id:
                    raise ValueError("Удалить команду может владелец.")
                await session.delete(team)
                await callback.message.answer("Команда и её поручения удалены.")
                return
            if data.action == "delete":
                if team.owner_id != callback.from_user.id:
                    raise ValueError("Недостаточно прав.")
                await callback.message.answer(
                    "Удалить команду, участников и все её поручения?",
                    reply_markup=markup(
                        [
                            [
                                team_button(
                                    "Да, удалить команду", team.id, "delete_yes"
                                ),
                                team_button("Отмена", team.id, "show"),
                            ]
                        ]
                    ),
                )
                return
            if data.action == "rotate":
                if team.owner_id != callback.from_user.id:
                    raise ValueError("Недостаточно прав.")
                await prompt(
                    callback.message,
                    state,
                    "rotate",
                    "Напиши новый пароль от 8 до 128 символов.",
                    assignment_team=team.id,
                )
                return
            if data.action in ("remove", "admin", "member", "leave"):
                await manage_member(
                    session,
                    actor_id=callback.from_user.id,
                    team_id=team.id,
                    user_id=(
                        callback.from_user.id
                        if data.action == "leave"
                        else data.user_id
                    ),
                    action=data.action,
                )
                if data.action in ("admin", "member"):
                    target = await membership(session, data.user_id, team.id)
                    await member_card(callback.message, team, member, target)
                else:
                    await callback.message.answer(
                        (
                            "Участник удалён из команды."
                            if data.action == "remove"
                            else "Ты вышел из команды."
                        ),
                        reply_markup=(
                            markup([[team_button("Участники", team.id, "members", 1)]])
                            if data.action == "remove"
                            else keyboard("Команды")
                        ),
                    )
                return
            if data.action == "surname":
                if member.role != "admin":
                    raise ValueError("Настройка доступна администратору.")
                team.require_last_name = not team.require_last_name
                await callback.message.answer(
                    (
                        "Фамилия теперь обязательна."
                        if team.require_last_name
                        else "Фамилия теперь необязательна."
                    ),
                    reply_markup=markup(
                        [
                            [
                                team_button(
                                    "Фамилия: "
                                    + (
                                        "обязательна"
                                        if team.require_last_name
                                        else "необязательна"
                                    ),
                                    team.id,
                                    "surname",
                                )
                            ],
                            [team_button("К команде", team.id, "show")],
                        ]
                    ),
                )
                return
            if data.action in ("member_show", "member_edit"):
                if member.role != "admin":
                    raise ValueError("Управление участниками доступно администратору.")
                target = await membership(session, data.user_id, team.id)
                if data.action == "member_edit":
                    await state.update_data(
                        profile_mode="admin",
                        profile_team=team.id,
                        profile_user=target.user_id,
                        profile_required_surname=team.require_last_name,
                    )
                    await profile_prompt(callback.message, state, "first")
                else:
                    await member_card(callback.message, team, member, target)
                return
            if data.action == "position":
                if member.role != "admin":
                    raise ValueError("Должность назначает администратор.")
                target = await membership(session, data.user_id, team.id)
                await prompt(
                    callback.message,
                    state,
                    "position",
                    f"Напиши должность для {member_label(target)}. Чтобы убрать должность, отправь «без должности».",
                    position_team=team.id,
                    position_user=data.user_id,
                )
                return
            if data.action == "members":
                if data.user_id > 1000000:
                    raise ValueError("Неверная страница.")
                users = (
                    await session.scalars(
                        select(TeamMember)
                        .where(TeamMember.team_id == team.id)
                        .order_by(TeamMember.first_name, TeamMember.user_id)
                        .offset(max(0, data.user_id - 1) * 10)
                        .limit(11)
                    )
                ).all()
                rows = []
                lines = [f"Участники команды {team.name}"]
                for target in users[:10]:
                    label = member_label(target)
                    lines.append(
                        f"{label} · {'Администратор' if target.role == 'admin' else 'Участник'}"
                    )
                    if member.role == "admin":
                        rows.append(
                            [
                                team_button(
                                    label[:100], team.id, "member_show", target.user_id
                                )
                            ]
                        )
                page = data.user_id or 1
                if len(users) > 10:
                    rows.append([team_button("Дальше", team.id, "members", page + 1)])
                if page > 1:
                    rows.append([team_button("Назад", team.id, "members", page - 1)])
                await callback.message.answer(
                    "\n".join(lines), reply_markup=markup(rows) if rows else None
                )
                return
            if data.action != "show":
                raise ValueError("Неизвестное действие.")
            rows = [
                [
                    team_button("Участники", team.id, "members", 1),
                    team_button("Выдать поручение", team.id, "assign"),
                ],
                [
                    InlineKeyboardButton(
                        text="Поручения команды",
                        callback_data=AssignmentPage(
                            mode="team", team_id=team.id
                        ).pack(),
                    )
                ],
            ]
            rows.append([team_button("Моё имя в команде", team.id, "profile")])
            if member.role == "admin":
                rows.append(
                    [
                        team_button(
                            "Фамилия: "
                            + (
                                "обязательна"
                                if team.require_last_name
                                else "необязательна"
                            ),
                            team.id,
                            "surname",
                        )
                    ]
                )
            if team.owner_id == callback.from_user.id:
                rows.append(
                    [
                        team_button("Сменить пароль", team.id, "rotate"),
                        team_button("Удалить команду", team.id, "delete"),
                    ]
                )
            else:
                rows.append([team_button("Выйти из команды", team.id, "leave")])
            await callback.message.answer(
                f"Команда {team.id}\n{team.name}\nРоль: {'Администратор' if member.role == 'admin' else 'Участник'}",
                reply_markup=markup(rows),
            )
    except ValueError as error:
        await callback.message.answer(str(error))


async def chosen_recipient(message, state, sessions, user_id, team_id, assignee_id):
    await state.update_data(assignment_team=team_id, assignment_recipient=assignee_id)
    data = await state.get_data()
    if data.get("delegated_task"):
        await finish_assignment(message, state, sessions, user_id)
    else:
        await prompt(
            message,
            state,
            "title",
            "Напиши поручение и срок одним сообщением. Например, «Подготовить отчёт завтра вечером». Можно без срока.",
            assignment_original=None,
        )


async def finish_assignment(message, state, sessions, user_id, due_at=None):
    data = await state.get_data()
    async with sessions.begin() as session:
        item = await create_assignment(
            session,
            issuer_id=user_id,
            assignee_id=data["assignment_recipient"],
            team_id=data["assignment_team"],
            title=data.get("assignment_title", ""),
            due_at=due_at,
            task_id=data.get("delegated_task"),
            creation_key=data.get("assignment_key"),
        )
    await send_notifications(message.bot, sessions)
    await state.set_state(None)
    await state.update_data(delegated_task=None, assignment_key=None)
    await message.answer(
        f"Поручение №{item.id} создано.",
        reply_markup=markup(
            [[assignment_button("Открыть поручение", item.id, "open")]]
        ),
    )


@router.message(
    StateFilter(
        "teams:name",
        "teams:password",
        "teams:join",
        "teams:delegate",
        "teams:recipient",
        "teams:title",
        "teams:deadline",
        "teams:rotate",
        "teams:position",
    ),
    F.text,
    ~F.text.startswith("/"),
)
async def team_value(
    message: Message, state: FSMContext, session_factory, redis, settings: BotSettings
):
    step = (await state.get_state()).split(":")[1]
    data = await state.get_data()
    text = message.text.strip()
    try:
        if step == "name":
            if not 1 <= len(text) <= 100:
                raise ValueError("Название — от 1 до 100 символов.")
            await prompt(
                message,
                state,
                "password",
                "Задай пароль от 8 до 128 символов.",
                team_name=text,
            )
        elif step == "password":
            if not 8 <= len(text) <= 128:
                raise ValueError("Пароль — от 8 до 128 символов.")
            await state.update_data(
                profile_mode="create",
                team_password=text,
                profile_required_surname=False,
            )
            await profile_prompt(message, state, "first")
        elif step == "join":
            count = await redis.eval(
                "local n=redis.call('INCR',KEYS[1]); if n==1 then redis.call('EXPIRE',KEYS[1],600) end; return n",
                1,
                f"team_join:{message.from_user.id}",
            )
            if count > 5:
                raise ValueError("Слишком много попыток. Попробуй через 10 минут.")
            number, password = text.split(maxsplit=1)
            async with session_factory() as session:
                team = await verify_team_password(
                    session, positive_id(number, 2**31), password
                )
            await state.update_data(
                profile_mode="join",
                profile_team=team.id,
                team_password=password,
                profile_required_surname=team.require_last_name,
            )
            await profile_prompt(message, state, "first")
        elif step == "delegate":
            from core.services.tasks import get_task

            async with session_factory() as session:
                task = await get_task(
                    session, user_id=message.from_user.id, task_id=positive_id(text)
                )
            if task is None:
                raise ValueError("Личная задача не найдена.")
            await state.update_data(delegated_task=task.id)
            await state.set_state(None)
            await team_list(message, session_factory, message.from_user.id, choose=True)
        elif step == "recipient":
            await chosen_recipient(
                message,
                state,
                session_factory,
                message.from_user.id,
                0,
                positive_id(text),
            )
        elif step == "title":
            async with session_factory() as session:
                user = await session.get(User, message.from_user.id)
            original = data.get("assignment_original")
            source = (
                f"Исходное поручение: {original}\nУточнение: {text}"
                if original
                else text
            )
            started = perf_counter()
            try:
                draft = await parse_task(
                    settings,
                    datetime.now(ZoneInfo(user.timezone)),
                    user.timezone,
                    text=source,
                )
            except (
                ClientError,
                TimeoutError,
                ValueError,
                KeyError,
                IndexError,
                TypeError,
            ) as error:
                await record_parse_result(
                    session_factory,
                    settings,
                    user_id=user.telegram_id,
                    from_voice=False,
                    duration_ms=int((perf_counter() - started) * 1000),
                    error_type=type(error).__name__,
                    request_text=source,
                    result_text=type(error).__name__,
                )
                await message.answer(
                    "ИИ пока недоступен. Поручение не отправлено. Повтори текст, когда API будет доступен."
                )
                return
            await record_parse_result(
                session_factory,
                settings,
                user_id=user.telegram_id,
                from_voice=False,
                duration_ms=int((perf_counter() - started) * 1000),
                request_text=source,
                result_text=draft.model_dump_json(),
            )
            if draft.kind == "not_task":
                await message.answer("Не нашёл поручения. Напиши, что нужно сделать.")
                return
            if draft.kind == "unclear_deadline":
                await state.update_data(assignment_original=source)
                await message.answer(
                    "Уточни срок, например «завтра вечером» или «без срока»."
                )
                return
            await state.update_data(
                assignment_title=draft.title, assignment_original=None
            )
            await finish_assignment(
                message, state, session_factory, message.from_user.id, draft.due_at
            )
        elif step == "position":
            position = None if text.lower() == "без должности" else text
            if position and len(position) > 100:
                raise ValueError("Должность — до 100 символов.")
            async with session_factory.begin() as session:
                actor = await membership(
                    session, message.from_user.id, data["position_team"]
                )
                if actor.role != "admin":
                    raise ValueError("Недостаточно прав.")
                target = await membership(
                    session, data["position_user"], data["position_team"]
                )
                target.position = position
                team = await session.get(Team, data["position_team"])
            await state.set_state(None)
            await member_card(message, team, actor, target)
        elif step == "rotate":
            if not 8 <= len(text) <= 128:
                raise ValueError("Пароль — от 8 до 128 символов.")
            encoded = await asyncio.to_thread(PASSWORDS.hash, text)
            async with session_factory.begin() as session:
                team = await session.get(
                    Team, data["assignment_team"], with_for_update=True
                )
                if team is None or team.owner_id != message.from_user.id:
                    raise ValueError("Недостаточно прав.")
                team.password_hash = encoded
            await state.set_state(None)
            await message.answer("Пароль изменён.")
    except (ValueError, KeyError) as error:
        await message.answer(
            str(error)
            if isinstance(error, ValueError)
            else "Диалог устарел. Начни действие заново через меню."
        )


async def assignment_list(message, sessions, user_id, mode, team_id, page):
    async with sessions() as session:
        query = select(Assignment)
        if mode == "inbox":
            query = query.where(Assignment.assignee_id == user_id)
        elif mode == "issued":
            query = query.where(Assignment.issuer_id == user_id)
        elif mode == "team":
            member = await membership(session, user_id, team_id)
            query = query.where(Assignment.team_id == team_id)
            if member.role != "admin":
                query = query.where(
                    or_(
                        Assignment.issuer_id == user_id,
                        Assignment.assignee_id == user_id,
                    )
                )
        else:
            raise ValueError("Неизвестный список.")
        items = (
            await session.scalars(
                query.order_by(Assignment.id.desc()).offset((page - 1) * 8).limit(9)
            )
        ).all()
    rows = [
        [
            assignment_button(
                f"№{item.id} · {item.title[:45]} · {LABELS[item.status]}",
                item.id,
                "open",
            )
        ]
        for item in items[:8]
    ]
    for label, number, enabled in (
        ("Назад", page - 1, page > 1),
        ("Дальше", page + 1, len(items) > 8),
    ):
        if enabled:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=label,
                        callback_data=AssignmentPage(
                            mode=mode, team_id=team_id, page=number
                        ).pack(),
                    )
                ]
            )
    await message.answer(
        "Поручения" if items else "Поручений пока нет.",
        reply_markup=markup(rows) if rows else None,
    )


@router.callback_query(AssignmentPage.filter())
async def assignment_page(
    callback: CallbackQuery, callback_data: AssignmentPage, session_factory
):
    await callback.answer()
    if (
        not isinstance(callback.message, Message)
        or not 1 <= callback_data.page <= 1000000
    ):
        return
    try:
        await assignment_list(
            callback.message,
            session_factory,
            callback.from_user.id,
            callback_data.mode,
            callback_data.team_id,
            callback_data.page,
        )
    except ValueError as error:
        await callback.message.answer(str(error))


async def assignment_card(message, sessions, user_id, item_id):
    async with sessions.begin() as session:
        item = await get_assignment(
            session, user_id=user_id, assignment_id=item_id, lock=True
        )
        if user_id == item.assignee_id and item.status == AssignmentStatus.SENT:
            item.status = AssignmentStatus.READ
            session.add(
                AssignmentEvent(assignment_id=item.id, actor_id=user_id, status="read")
            )
        card_text = await assignment_text(session, item, user_id)
        latest = await session.scalar(
            select(AssignmentMessage)
            .where(AssignmentMessage.assignment_id == item.id)
            .order_by(AssignmentMessage.id.desc())
            .limit(1)
        )
    await send_notifications(message.bot, sessions)
    extra = f"\nПоследнее сообщение: {latest.body[:500]}" if latest else ""
    await message.answer(
        card_text + extra,
        reply_markup=assignment_keyboard(item, user_id),
    )


@router.callback_query(AssignmentAction.filter())
async def assignment_action(
    callback: CallbackQuery,
    callback_data: AssignmentAction,
    state: FSMContext,
    session_factory,
):
    data = callback_data
    await callback.answer()
    if (
        not isinstance(callback.message, Message)
        or not 0 < data.assignment_id < 2**63
        or not 1 <= data.page <= 1000000
    ):
        return
    try:
        if data.action in ("message", "submitted", "revision"):
            async with session_factory() as session:
                item = await get_assignment(
                    session,
                    user_id=callback.from_user.id,
                    assignment_id=data.assignment_id,
                )
                if callback.from_user.id not in (item.issuer_id, item.assignee_id):
                    raise ValueError("Недостаточно прав.")
            await prompt(
                callback.message,
                state,
                "note",
                "Напиши сообщение, результат работы или причину доработки до 1500 символов.",
                note_assignment=item.id,
                note_action=data.action,
            )
        elif data.action == "history":
            async with session_factory() as session:
                item = await get_assignment(
                    session,
                    user_id=callback.from_user.id,
                    assignment_id=data.assignment_id,
                )
                notes = (
                    await session.scalars(
                        select(AssignmentMessage)
                        .where(AssignmentMessage.assignment_id == data.assignment_id)
                        .order_by(AssignmentMessage.id.desc())
                        .offset(data.page - 1)
                        .limit(2)
                    )
                ).all()
                author_name = (
                    await participant_label(session, item.team_id, notes[0].author_id)
                    if notes
                    else ""
                )
            rows = [
                [assignment_button("Открыть поручение", data.assignment_id, "open")]
            ]
            if len(notes) > 1:
                rows.append(
                    [
                        assignment_button(
                            "Ранее", data.assignment_id, "history", data.page + 1
                        )
                    ]
                )
            if data.page > 1:
                rows.append(
                    [
                        assignment_button(
                            "Новее", data.assignment_id, "history", data.page - 1
                        )
                    ]
                )
            await callback.message.answer(
                (
                    discussion_text(item, author_name, notes[0].body)
                    if notes
                    else "Обсуждение пусто."
                ),
                reply_markup=markup(rows),
            )
        else:
            if data.action != "open":
                async with session_factory.begin() as session:
                    await transition_assignment(
                        session,
                        user_id=callback.from_user.id,
                        assignment_id=data.assignment_id,
                        action=data.action,
                    )
            await assignment_card(
                callback.message,
                session_factory,
                callback.from_user.id,
                data.assignment_id,
            )
    except ValueError as error:
        await callback.message.answer(str(error))


@router.message(StateFilter("teams:note"), F.text, ~F.text.startswith("/"))
async def assignment_note(message: Message, state: FSMContext, session_factory):
    data = await state.get_data()
    try:
        async with session_factory.begin() as session:
            if data["note_action"] == "message":
                await assignment_message(
                    session,
                    user_id=message.from_user.id,
                    assignment_id=data["note_assignment"],
                    body=message.text,
                    message_id=message.message_id,
                )
            else:
                await transition_assignment(
                    session,
                    user_id=message.from_user.id,
                    assignment_id=data["note_assignment"],
                    action=data["note_action"],
                    note=message.text,
                    message_id=message.message_id,
                )
        await send_notifications(message.bot, session_factory)
        await state.set_state(None)
        await assignment_card(
            message, session_factory, message.from_user.id, data["note_assignment"]
        )
    except (ValueError, KeyError) as error:
        await message.answer(
            str(error)
            if isinstance(error, ValueError)
            else "Диалог устарел. Открой поручение заново."
        )


async def open_assignment_link(message, state, sessions, user_id, payload):
    if not payload.startswith("assign_"):
        return False
    try:
        _, team_number, recipient = payload.split("_")
        team_number = positive_id(team_number, 2**31)
        recipient = positive_id(recipient)
        async with sessions() as session:
            await membership(session, user_id, team_number)
            await membership(session, recipient, team_number)
        await state.update_data(
            assignment_key=uuid4().hex, delegated_task=None, start_assignment=None
        )
        await chosen_recipient(
            message, state, sessions, user_id, team_number, recipient
        )
    except ValueError:
        await message.answer(
            "Ссылка на поручение недоступна. Проверь своё участие в команде."
        )
    return True


@router.inline_query()
async def select_inline_recipient(inline_query, session_factory):
    from aiogram.types import InlineQueryResultArticle, InputTextMessageContent
    from sqlalchemy import and_
    from sqlalchemy.orm import aliased
    from core.services.terms import has_current_consent

    async with session_factory() as session:
        if not await has_current_consent(session, inline_query.from_user.id, require_active=True):
            await inline_query.answer([], is_personal=True, cache_time=0)
            return
        mine = aliased(TeamMember)
        query = (
            select(User, Team, TeamMember)
            .join(TeamMember, TeamMember.user_id == User.telegram_id)
            .join(Team, Team.id == TeamMember.team_id)
            .join(
                mine,
                and_(
                    mine.team_id == Team.id, mine.user_id == inline_query.from_user.id
                ),
            )
        )
        query = query.where(
            User.telegram_id != inline_query.from_user.id,
            ~User.is_blocked,
            TeamMember.first_name.is_not(None),
        )
        if inline_query.query.strip():
            query = query.where(
                or_(
                    TeamMember.first_name.icontains(
                        inline_query.query.strip(), autoescape=True
                    ),
                    TeamMember.last_name.icontains(
                        inline_query.query.strip(), autoescape=True
                    ),
                )
            )
        users = (
            await session.execute(query.order_by(User.telegram_id, Team.id).limit(10))
        ).all()
    me = await inline_query.bot.me()
    articles = []
    for user, team, member in users:
        articles.append(
            InlineQueryResultArticle(
                id=f"{team.id}_{user.telegram_id}",
                title=f"{member_label(member)} · {team.name}"[:100],
                description="Выдать поручение",
                input_message_content=InputTextMessageContent(
                    message_text=f"Исполнитель: {member_label(member)}. Команда {team.name}."
                ),
                reply_markup=markup(
                    [
                        [
                            InlineKeyboardButton(
                                text="Выдать поручение",
                                url=f"https://t.me/{me.username}?start=assign_{team.id}_{user.telegram_id}",
                            )
                        ]
                    ]
                ),
            )
        )
    await inline_query.answer(articles, is_personal=True, cache_time=5)


async def profile_prompt(message, state, field):
    await state.set_state("team_profile:" + field)
    data = await state.get_data()
    text = {
        "first": "Как тебя зовут? Имя обязательно для участия в команде.",
        "last": "Введи фамилию."
        + (
            " В этой команде она обязательна."
            if data.get("profile_required_surname")
            else " Её можно пропустить."
        ),
        "position": "Введи должность или пропусти этот шаг.",
    }[field]
    if data.get("profile_mode") == "admin":
        text = {
            "first": "Введи новое имя участника.",
            "last": "Введи фамилию участника."
            + (
                " Фамилия обязательна."
                if data.get("profile_required_surname")
                else " Её можно пропустить."
            ),
            "position": "Введи должность участника или пропусти этот шаг.",
        }[field]
    optional = field == "position" or (
        field == "last" and not data.get("profile_required_surname")
    )
    rows = (
        [[InlineKeyboardButton(text="Пропустить", callback_data="profile_skip")]]
        if optional
        else []
    )
    await message.answer(
        text, reply_markup=markup(rows) if rows else keyboard("Команды")
    )


async def profile_value(message, state, sessions, user_id, value):
    step = (await state.get_state() or "").removeprefix("team_profile:")
    data = await state.get_data()
    if step not in ("first", "last", "position"):
        raise ValueError("Диалог устарел. Открой команду снова.")
    if step == "first":
        first, _, _ = identity(value)
        await state.update_data(profile_first=first)
        await profile_prompt(message, state, "last")
        return
    if step == "last":
        if not value and data.get("profile_required_surname"):
            raise ValueError("В этой команде фамилия обязательна.")
        identity(data["profile_first"], value)
        await state.update_data(profile_last=value)
        await profile_prompt(message, state, "position")
        return
    first, last, position = identity(
        data["profile_first"], data.get("profile_last"), value
    )
    async with sessions.begin() as session:
        if data["profile_mode"] == "create":
            team = await create_team(
                session,
                owner_id=user_id,
                name=data["team_name"],
                password=data["team_password"],
            )
            await session.flush()
            member = await membership(session, user_id, team.id)
            member.first_name, member.last_name, member.position = first, last, position
        elif data["profile_mode"] == "join":
            team = await join_team(
                session,
                user_id=user_id,
                team_id=data["profile_team"],
                password=data["team_password"],
                first_name=first,
                last_name=last,
                position=position,
            )
        else:
            team = await session.get(Team, data["profile_team"])
            if team is None or (team.require_last_name and not last):
                raise ValueError(
                    "В команде требуется фамилия. Начни заполнение профиля заново."
                )
            target_id = user_id
            if data["profile_mode"] == "admin":
                actor = await membership(session, user_id, team.id)
                if actor.role != "admin":
                    raise ValueError("Недостаточно прав.")
                target_id = data["profile_user"]
            member = await membership(session, target_id, team.id)
            member.first_name, member.last_name, member.position = first, last, position
    await state.set_state(None)
    await state.update_data(team_password=None, profile_first=None, profile_last=None)
    text = (
        f"Команда создана. Номер {team.id}. Передай номер и пароль участникам."
        if data["profile_mode"] == "create"
        else f"Профиль в команде «{team.name}» сохранён."
    )
    await message.answer(
        text,
        reply_markup=markup(
            [[team_button("К участнику", team.id, "member_show", data["profile_user"])]]
            if data["profile_mode"] == "admin"
            else [[team_button("Открыть команду", team.id, "show")]]
        ),
    )


@router.message(
    StateFilter("team_profile:first", "team_profile:last", "team_profile:position"),
    F.text,
    ~F.text.startswith("/"),
)
async def receive_profile(message: Message, state: FSMContext, session_factory):
    try:
        await profile_value(
            message, state, session_factory, message.from_user.id, message.text.strip()
        )
    except ValueError as error:
        await message.answer(str(error))


@router.callback_query(F.data == "profile_skip")
async def skip_profile(callback: CallbackQuery, state: FSMContext, session_factory):
    await callback.answer()
    try:
        if isinstance(callback.message, Message):
            await profile_value(
                callback.message, state, session_factory, callback.from_user.id, None
            )
    except ValueError as error:
        await callback.message.answer(str(error))


async def member_card(message, team, actor, target):
    rows = [
        [team_button("Изменить данные", team.id, "member_edit", target.user_id)],
        [team_button("Изменить должность", team.id, "position", target.user_id)],
    ]
    if target.user_id != team.owner_id:
        if actor.user_id == team.owner_id:
            rows.append(
                [
                    team_button(
                        (
                            "Снять администратора"
                            if target.role == "admin"
                            else "Назначить администратором"
                        ),
                        team.id,
                        "member" if target.role == "admin" else "admin",
                        target.user_id,
                    )
                ]
            )
        if target.role != "admin" or actor.user_id == team.owner_id:
            rows.append(
                [team_button("Удалить участника", team.id, "remove", target.user_id)]
            )
    rows.append([team_button("К участникам", team.id, "members", 1)])
    await message.answer(
        f"{member_label(target)}\nРоль: {'Администратор' if target.role == 'admin' else 'Участник'}",
        reply_markup=markup(rows),
    )
