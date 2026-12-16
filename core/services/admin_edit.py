import asyncio
from datetime import UTC, datetime
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete
from core.models import (
    Assignment,
    AssignmentEvent,
    next_task_number,
    AssignmentStatus,
    Notification,
    Recurrence,
    Task,
    TaskStatus,
    Team,
    TeamMember,
    User,
)
from core.services.tasks import change_status
from core.services.teams import (
    PASSWORDS,
    assignment_text,
    identity,
    manage_member,
    membership,
)


def number(value):
    result = int(value)
    if not 0 < result < 2**63:
        raise ValueError("Неверный номер записи.")
    return result


def short_text(value, maximum, *, required=False):
    value = str(value or "").strip()
    if (required and not value) or len(value) > maximum:
        raise ValueError(
            f"Значение должно содержать {'от 1 ' if required else ''}до {maximum} символов."
        )
    return value or None


def clock(value):
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", str(value)):
        raise ValueError("Время нужно указать в формате ЧЧ:ММ.")
    return datetime.strptime(str(value), "%H:%M").time()


def deadline(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value))
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


async def edit_user(session, target, data):
    if {"telegram_id", "first_name", "username"} & data.keys():
        raise ValueError("Telegram ID, имя и username изменять нельзя.")
    user = await session.get(User, number(target), with_for_update=True)
    if user is None:
        raise ValueError("Пользователь не найден.")
    zone = str(data.get("timezone", user.timezone)).strip()
    try:
        ZoneInfo(zone)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Неизвестный часовой пояс.") from None
    user.timezone = zone
    user.morning_report_time = clock(
        data.get(
            "morning_report_time",
            (
                user.morning_report_time.strftime("%H:%M")
                if user.morning_report_time
                else ""
            ),
        )
    )
    user.evening_report_time = clock(
        data.get(
            "evening_report_time",
            (
                user.evening_report_time.strftime("%H:%M")
                if user.evening_report_time
                else ""
            ),
        )
    )
    user.is_blocked = data.get("is_blocked") == "yes"
    return "Настройки профиля"


async def edit_task(session, task, data):
    owner_id = number(data.get("user_id", task.user_id))
    owner = await session.get(User, owner_id)
    if owner is None:
        raise ValueError("Владелец не найден.")
    if owner_id != task.user_id:
        from sqlalchemy import select

        linked = await session.scalar(
            select(Assignment.id)
            .where(Assignment.task_id == task.id, Assignment.issuer_id != owner_id)
            .limit(1)
        )
        if linked:
            raise ValueError(
                "Сначала убери связь с поручением или измени его заказчика."
            )
    title = short_text(data.get("title"), 500, required=True)
    short = short_text(data.get("short_title", task.short_title), 80)
    if short and len(short.split()) > 2:
        raise ValueError("Краткое описание — до двух слов.")
    due = deadline(data.get("due_at"))
    raw_rule = data.get("recurrence", task.recurrence)
    rule = Recurrence(str(raw_rule)) if raw_rule else None
    status = TaskStatus(str(data.get("status", task.status.value)))
    if owner_id != task.user_id:
        task.number = await session.scalar(next_task_number(owner_id))
    task.user_id, task.title, task.short_title, task.due_at = (
        owner_id,
        title,
        short,
        due,
    )
    task.recurrence = rule if due else None
    if task.recurrence:
        local = due.astimezone(ZoneInfo(owner.timezone))
        day = int(data.get("recurrence_day") or local.day)
        if not 1 <= day <= 31:
            raise ValueError("Число месяца — от 1 до 31.")
        task.recurrence_day = day
        task.recurrence_time = clock(data.get("recurrence_time")) or local.time()
    else:
        task.recurrence_day = task.recurrence_time = None
    if status == TaskStatus.OVERDUE and (due is None or due > datetime.now(UTC)):
        status = TaskStatus.NEW
    await change_status(session, user_id=owner_id, task_id=task.id, status=status)


async def edit_team(session, target, data):
    team_id = number(target)
    team = await session.get(Team, team_id, with_for_update=True)
    if team is None or team_id == 0:
        raise ValueError("Команда не найдена.")
    name = short_text(data.get("name"), 100, required=True)
    owner_id = number(data.get("owner_id", team.owner_id))
    owner = await membership(session, owner_id, team.id)
    password = str(data.get("password", ""))
    if password:
        if not 8 <= len(password) <= 128:
            raise ValueError("Пароль команды — от 8 до 128 символов.")
        team.password_hash = await asyncio.to_thread(PASSWORDS.hash, password)
    team.name, team.owner_id = name, owner_id
    owner.role = "admin"
    team.require_last_name = data.get("require_last_name") == "yes"
    return "Настройки команды"


async def edit_member(session, target, data):
    team_id = number(data.get("team_id"))
    team = await session.get(Team, team_id, with_for_update=True)
    if team is None:
        raise ValueError("Команда не найдена.")
    member = await membership(session, number(target), team_id)
    first, last, position = identity(
        data.get("first_name"), data.get("last_name"), data.get("position")
    )
    if team.require_last_name and not last:
        raise ValueError("В этой команде фамилия обязательна.")
    role = str(data.get("role", member.role))
    if role not in ("admin", "member") or (
        member.user_id == team.owner_id and role != "admin"
    ):
        raise ValueError("Владелец команды должен оставаться администратором.")
    member.first_name, member.last_name, member.position, member.role = (
        first,
        last,
        position,
        role,
    )
    return f"Участник команды {team_id}"


async def remove_member(session, target, data):
    if data.get("confirm") != "yes":
        raise ValueError("Подтверди удаление участника.")
    team_id = number(data.get("team_id"))
    team = await session.get(Team, team_id, with_for_update=True)
    if team is None or not team.owner_id:
        raise ValueError("Команда не найдена.")
    await manage_member(
        session,
        actor_id=team.owner_id,
        team_id=team.id,
        user_id=number(target),
        action="remove",
    )
    return f"Участник команды {team_id}"


async def edit_assignment(session, target, data):
    item = await session.get(Assignment, number(target), with_for_update=True)
    if item is None:
        raise ValueError("Поручение не найдено.")
    team_id = int(data.get("team_id", item.team_id))
    team = await session.get(Team, team_id)
    if team is None:
        raise ValueError("Команда не найдена.")
    issuer = number(data.get("issuer_id", item.issuer_id))
    assignee = number(data.get("assignee_id", item.assignee_id))
    if issuer == assignee:
        raise ValueError("Заказчик и исполнитель должны различаться.")
    for user_id in (issuer, assignee):
        if await session.get(User, user_id) is None:
            raise ValueError("Участник не найден.")
        if team_id:
            await membership(session, user_id, team_id)
    task_id = number(data["task_id"]) if data.get("task_id") else None
    if task_id:
        task = await session.get(Task, task_id)
        if task is None or task.user_id != issuer:
            raise ValueError("Связанная задача должна принадлежать заказчику.")
    title = short_text(data.get("title"), 500, required=True)
    due = deadline(data.get("due_at"))
    status = AssignmentStatus(str(data.get("status", item.status.value)))
    # Keep undelivered discussion only for the original participants.
    obsolete = delete(Notification).where(
        Notification.assignment_id == item.id, Notification.delivered_at.is_(None)
    )
    if team_id == item.team_id and {issuer, assignee} == {item.issuer_id, item.assignee_id}:
        obsolete = obsolete.where(Notification.kind != "discussion")
    await session.execute(obsolete)
    old_status = item.status
    item.team_id, item.issuer_id, item.assignee_id, item.task_id = (
        team_id,
        issuer,
        assignee,
        task_id,
    )
    item.title, item.due_at, item.status, item.updated_at = (
        title,
        due,
        status,
        datetime.now(UTC),
    )
    if old_status != status:
        session.add(
            AssignmentEvent(assignment_id=item.id, actor_id=issuer, status=status.value)
        )
    if status == AssignmentStatus.COMPLETED and old_status != status and task_id:
        await change_status(
            session, user_id=issuer, task_id=task_id, status=TaskStatus.COMPLETED
        )
    for recipient in (issuer, assignee):
        session.add(
            Notification(
                user_id=recipient,
                assignment_id=item.id,
                kind="assignment",
                body="Поручение изменено администратором.\n\n"
                + await assignment_text(session, item, recipient),
            )
        )
    return "Данные поручения"
