import asyncio
from datetime import UTC, datetime
from secrets import randbelow
from zoneinfo import ZoneInfo

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from core.models import (
    Assignment,
    AssignmentEvent,
    AssignmentMessage,
    AssignmentStatus,
    Notification,
    Task,
    TaskStatus,
    Team,
    TeamMember,
    User,
)
from core.services.tasks import change_status, get_task
from core.services.terms import has_current_consent

PASSWORDS = PasswordHasher()
LABELS = {
    AssignmentStatus.SENT: "Отправлено",
    AssignmentStatus.READ: "Открыто",
    AssignmentStatus.ACCEPTED: "Принято",
    AssignmentStatus.IN_PROGRESS: "В работе",
    AssignmentStatus.SUBMITTED: "На проверке",
    AssignmentStatus.REVISION: "На доработке",
    AssignmentStatus.COMPLETED: "Принято заказчиком",
    AssignmentStatus.DECLINED: "Отклонено",
    AssignmentStatus.CANCELLED: "Отменено",
}
CLOSED = (
    AssignmentStatus.COMPLETED,
    AssignmentStatus.DECLINED,
    AssignmentStatus.CANCELLED,
)


async def create_team(
    session: AsyncSession, *, owner_id: int, name: str, password: str
) -> Team:
    name = name.strip()
    if not 1 <= len(name) <= 100 or not 8 <= len(password) <= 128:
        raise ValueError("Название — до 100 символов, пароль — от 8 до 128 символов.")
    encoded = await asyncio.to_thread(PASSWORDS.hash, password)
    for _ in range(10):
        team = await session.scalar(
            insert(Team)
            .values(
                id=100000 + randbelow(900000),
                name=name,
                owner_id=owner_id,
                password_hash=encoded,
            )
            .on_conflict_do_nothing()
            .returning(Team)
        )
        if team is not None:
            session.add(TeamMember(team_id=team.id, user_id=owner_id, role="admin"))
            return team
    raise ValueError("Не удалось подобрать номер команды. Попробуй ещё раз.")


def identity(first_name, last_name=None, position=None):
    first_name = (first_name or "").strip()
    last_name = (last_name or "").strip() or None
    position = (position or "").strip() or None
    if not 1 <= len(first_name) <= 80 or any(char in first_name for char in "\n\r"):
        raise ValueError("Введи имя от 1 до 80 символов одной строкой.")
    if any(
        value and (len(value) > 100 or "\n" in value or "\r" in value)
        for value in (last_name, position)
    ):
        raise ValueError("Фамилия и должность — до 100 символов одной строкой.")
    return first_name, last_name, position


def member_label(member):
    if member is None or not member.first_name:
        return "Имя не заполнено"
    name = " ".join(filter(None, (member.first_name, member.last_name)))
    return name + (f" · {member.position}" if member.position else "")


async def participant_label(session, team_id, user_id):
    member = await session.get(TeamMember, (team_id, user_id))
    return member_label(member)


async def verify_team_password(session, team_id, password):
    team = await session.get(Team, team_id)
    if team is None or team.id == 0:
        raise ValueError("Неверный номер команды или пароль.")
    try:
        valid = await asyncio.to_thread(PASSWORDS.verify, team.password_hash, password)
    except VerificationError:
        valid = False
    if not valid:
        raise ValueError("Неверный номер команды или пароль.")
    return team


async def join_team(
    session: AsyncSession,
    *,
    user_id: int,
    team_id: int,
    password: str,
    first_name: str | None = None,
    last_name: str | None = None,
    position: str | None = None,
) -> Team:
    team = await verify_team_password(session, team_id, password)
    first_name, last_name, position = identity(first_name, last_name, position)
    if team.require_last_name and not last_name:
        raise ValueError("В этой команде фамилия обязательна.")
    await session.execute(
        insert(TeamMember)
        .values(
            team_id=team.id,
            user_id=user_id,
            first_name=first_name,
            last_name=last_name,
            position=position,
        )
        .on_conflict_do_update(
            index_elements=[TeamMember.team_id, TeamMember.user_id],
            set_={
                "first_name": first_name,
                "last_name": last_name,
                "position": position,
            },
        )
    )
    return team


async def membership(session: AsyncSession, user_id: int, team_id: int) -> TeamMember:
    member = await session.get(TeamMember, (team_id, user_id))
    if member is None:
        raise ValueError("Ты не состоишь в этой команде.")
    return member


async def discard_pending_cards(session, assignment_id):
    await session.execute(
        delete(Notification).where(
            Notification.assignment_id == assignment_id,
            Notification.delivered_at.is_(None),
            Notification.kind == "assignment",
        )
    )


async def manage_member(
    session: AsyncSession, *, actor_id: int, team_id: int, user_id: int, action: str
) -> None:
    team = await session.get(Team, team_id, with_for_update=True)
    if team is None or team.id == 0:
        raise ValueError("Команда не найдена.")
    actor = await membership(session, actor_id, team_id)
    target = await membership(session, user_id, team_id)
    if user_id == team.owner_id:
        raise ValueError("Владелец может удалить команду целиком.")
    if action == "leave":
        if actor_id != user_id:
            raise ValueError("Можно выйти только от своего имени.")
    elif actor.role != "admin" or (
        action in ("admin", "member") and team.owner_id != actor_id
    ):
        raise ValueError("Недостаточно прав.")
    if action in ("leave", "remove"):
        await session.delete(target)
        assignments = (
            await session.scalars(
                select(Assignment)
                .where(
                    Assignment.team_id == team_id,
                    or_(
                        Assignment.issuer_id == user_id,
                        Assignment.assignee_id == user_id,
                    ),
                    ~Assignment.status.in_(CLOSED),
                )
                .with_for_update()
            )
        ).all()
        for item in assignments:
            await discard_pending_cards(session, item.id)
            item.status = AssignmentStatus.CANCELLED
            item.updated_at = datetime.now(UTC)
            session.add(
                AssignmentEvent(
                    assignment_id=item.id, actor_id=actor_id, status=item.status.value
                )
            )
            recipient = (
                item.issuer_id if item.assignee_id == user_id else item.assignee_id
            )
            session.add(
                Notification(
                    user_id=recipient,
                    assignment_id=item.id,
                    body=f"Поручение №{item.id} отменено после выхода участника.",
                )
            )
    elif action in ("admin", "member"):
        target.role = action
    else:
        raise ValueError("Неизвестное действие.")


async def get_assignment(
    session: AsyncSession, *, user_id: int, assignment_id: int, lock: bool = False
) -> Assignment:
    query = select(Assignment).where(Assignment.id == assignment_id)
    if lock:
        query = query.with_for_update()
    item = await session.scalar(query)
    if item is None:
        raise ValueError("Поручение не найдено.")
    if user_id not in (item.issuer_id, item.assignee_id):
        member = await session.get(TeamMember, (item.team_id, user_id))
        if member is None or member.role != "admin":
            raise ValueError("Поручение недоступно.")
    return item


async def assignment_text(session, item, viewer_id):
    user = await session.get(User, viewer_id)
    team = await session.get(Team, item.team_id)
    issuer = await participant_label(session, item.team_id, item.issuer_id)
    assignee = await participant_label(session, item.team_id, item.assignee_id)
    zone = ZoneInfo(user.timezone if user else "Europe/Moscow")
    deadline = (
        item.due_at.astimezone(zone).strftime("%d.%m.%Y %H:%M")
        if item.due_at
        else "без срока"
    )
    return (
        f"Поручение №{item.id} · {team.name if team else 'Команда'}\n{item.title}"
        f"\nЗаказчик: {issuer}\nИсполнитель: {assignee}\n{LABELS[item.status]}\nСрок: {deadline}"
    )


def discussion_text(item, sender_name, body):
    return f"{item.title}\nПоручение №{item.id}\n{sender_name}\n-------\n{body}"


async def create_assignment(
    session: AsyncSession,
    *,
    issuer_id: int,
    assignee_id: int,
    team_id: int,
    title: str,
    due_at=None,
    task_id=None,
    creation_key=None,
) -> Assignment:
    if issuer_id == assignee_id:
        raise ValueError("Выбери другого исполнителя.")
    if team_id == 0:
        await session.execute(
            insert(Team).values(id=0, name="Личные поручения").on_conflict_do_nothing()
        )
    else:
        await membership(session, issuer_id, team_id)
        await membership(session, assignee_id, team_id)
    if not await has_current_consent(session, assignee_id, require_active=True):
        raise ValueError(
            "Исполнитель недоступен или не принял действующие документы."
        )
    if task_id is not None:
        task = await get_task(session, user_id=issuer_id, task_id=task_id, lock=True)
        if task is None:
            raise ValueError("Личная задача не найдена.")
        title, due_at = task.title, task.due_at
    title = title.strip()
    if not 1 <= len(title) <= 500:
        raise ValueError("Название поручения — от 1 до 500 символов.")
    item = await session.scalar(
        insert(Assignment)
        .values(
            team_id=team_id,
            issuer_id=issuer_id,
            assignee_id=assignee_id,
            title=title,
            due_at=due_at,
            task_id=task_id,
            creation_key=creation_key,
        )
        .on_conflict_do_nothing(constraint="uq_assignment_creation")
        .returning(Assignment)
    )
    if item is None:
        return (
            await session.scalars(
                select(Assignment).where(
                    Assignment.issuer_id == issuer_id,
                    Assignment.creation_key == creation_key,
                )
            )
        ).one()
    session.add(
        AssignmentEvent(
            assignment_id=item.id, actor_id=issuer_id, status=item.status.value
        )
    )
    card = await assignment_text(session, item, assignee_id)
    session.add(
        Notification(
            user_id=assignee_id,
            assignment_id=item.id,
            body=card,
            kind="assignment",
        )
    )
    return item


async def assignment_message(
    session: AsyncSession,
    *,
    user_id: int,
    assignment_id: int,
    body: str,
    message_id: int | None = None,
) -> AssignmentMessage:
    item = await get_assignment(
        session, user_id=user_id, assignment_id=assignment_id, lock=True
    )
    if user_id not in (item.issuer_id, item.assignee_id):
        raise ValueError("Обсуждение доступно заказчику и исполнителю.")
    body = body.strip()
    if not 1 <= len(body) <= 1500:
        raise ValueError("Сообщение — от 1 до 1500 символов.")
    row = await session.scalar(
        insert(AssignmentMessage)
        .values(
            assignment_id=item.id, author_id=user_id, body=body, message_id=message_id
        )
        .on_conflict_do_nothing(constraint="uq_assignment_message")
        .returning(AssignmentMessage)
    )
    if row is None:
        return (
            await session.scalars(
                select(AssignmentMessage).where(
                    AssignmentMessage.assignment_id == item.id,
                    AssignmentMessage.author_id == user_id,
                    AssignmentMessage.message_id == message_id,
                )
            )
        ).one()
    other = item.issuer_id if user_id == item.assignee_id else item.assignee_id
    author_name = await participant_label(session, item.team_id, user_id)
    session.add(
        Notification(
            user_id=other,
            assignment_id=item.id,
            kind="discussion",
            body=discussion_text(item, author_name, body),
        )
    )
    return row


async def transition_assignment(
    session: AsyncSession,
    *,
    user_id: int,
    assignment_id: int,
    action: str,
    note: str = "",
    message_id: int | None = None,
) -> Assignment:
    item = await get_assignment(
        session, user_id=user_id, assignment_id=assignment_id, lock=True
    )
    receiver = {
        "accepted": (AssignmentStatus.SENT, AssignmentStatus.READ),
        "in_progress": (AssignmentStatus.ACCEPTED, AssignmentStatus.REVISION),
        "submitted": (
            AssignmentStatus.ACCEPTED,
            AssignmentStatus.IN_PROGRESS,
            AssignmentStatus.REVISION,
        ),
        "declined": (AssignmentStatus.SENT, AssignmentStatus.READ),
    }
    issuer = {
        "completed": (AssignmentStatus.SUBMITTED,),
        "revision": (AssignmentStatus.SUBMITTED,),
        "cancelled": tuple(
            status for status in AssignmentStatus if status not in CLOSED
        ),
    }
    transitions = (
        receiver
        if user_id == item.assignee_id and action in receiver
        else issuer if user_id == item.issuer_id else {}
    )
    if action not in transitions:
        raise ValueError("Недостаточно прав для этого действия.")
    target = AssignmentStatus(action)
    if item.status == target:
        return item
    if item.status not in transitions[action]:
        raise ValueError("Этап поручения изменился. Открой карточку заново.")
    if action in ("submitted", "revision") and not note.strip():
        raise ValueError("Опиши результат или причину доработки.")
    if note:
        await assignment_message(
            session,
            user_id=user_id,
            assignment_id=item.id,
            body=note,
            message_id=message_id,
        )
    await discard_pending_cards(session, item.id)
    item.status = target
    item.updated_at = datetime.now(UTC)
    session.add(
        AssignmentEvent(assignment_id=item.id, actor_id=user_id, status=target.value)
    )
    other = item.issuer_id if user_id == item.assignee_id else item.assignee_id
    session.add(
        Notification(
            user_id=other,
            assignment_id=item.id,
            body=f"Поручение №{item.id}: {LABELS[target]}\n{item.title}",
        )
    )
    if action == "completed" and item.task_id is not None:
        await change_status(
            session,
            user_id=item.issuer_id,
            task_id=item.task_id,
            status=TaskStatus.COMPLETED,
        )
    return item
