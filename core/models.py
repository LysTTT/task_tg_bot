from datetime import datetime, time
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Integer,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Text,
    Time,
    UniqueConstraint,
    false,
    func,
    text,
    update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class TermsVersion(Base):
    __tablename__ = "terms_versions"
    __table_args__ = (
        Index(
            "uq_terms_versions_current",
            "is_current",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    version: Mapped[str] = mapped_column(Text, unique=True)
    url_terms: Mapped[str] = mapped_column(Text)
    url_privacy: Mapped[str] = mapped_column(Text)
    published_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    is_current: Mapped[bool] = mapped_column(Boolean, server_default=false())


class User(Base):
    __tablename__ = "users"

    telegram_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    last_task_number: Mapped[int] = mapped_column(BigInteger, server_default="0")
    username: Mapped[str | None] = mapped_column(Text)
    first_name: Mapped[str] = mapped_column(Text)
    timezone: Mapped[str] = mapped_column(Text, server_default="Europe/Moscow")
    morning_report_time: Mapped[time | None] = mapped_column(Time)
    evening_report_time: Mapped[time | None] = mapped_column(Time)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    terms_version: Mapped[str | None] = mapped_column(
        Text, ForeignKey("terms_versions.version")
    )
    terms_accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    is_blocked: Mapped[bool] = mapped_column(Boolean, server_default=false())


class TaskStatus(StrEnum):
    NEW = "new"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    OVERDUE = "overdue"
    POSTPONED = "postponed"
    CANCELLED = "cancelled"


def _task_status_type(name: str) -> Enum:
    return Enum(
        TaskStatus,
        name=name,
        native_enum=False,
        create_constraint=True,
        values_callable=lambda statuses: [status.value for status in statuses],
    )


class Recurrence(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


def next_task_number(user_id: int):
    return (
        update(User)
        .where(User.telegram_id == user_id)
        .values(last_task_number=User.last_task_number + 1)
        .returning(User.last_task_number)
    )


def _allocate_task_number(context):
    user_id = context.get_current_parameters()["user_id"]
    return context.connection.scalar(next_task_number(user_id))


class Task(Base):
    __tablename__ = "tasks"
    number: Mapped[int] = mapped_column(BigInteger, default=_allocate_task_number)
    __table_args__ = (
        UniqueConstraint("user_id", "number", name="uq_tasks_user_number"),
        UniqueConstraint("user_id", "creation_key", name="uq_tasks_user_creation_key"),
        CheckConstraint(
            "recurrence IS NULL OR (due_at IS NOT NULL AND recurrence_day BETWEEN 1 AND 31 "
            "AND recurrence_day IS NOT NULL AND recurrence_time IS NOT NULL)",
            name="ck_tasks_recurrence_schedule",
        ),
    )
    recurrence: Mapped[Recurrence | None] = mapped_column(Enum(
        Recurrence, name="task_recurrence", native_enum=False, create_constraint=True,
        values_callable=lambda rules: [rule.value for rule in rules],
    ))
    recurrence_day: Mapped[int | None] = mapped_column(Integer)
    recurrence_time: Mapped[time | None] = mapped_column(Time)

    creation_key: Mapped[str | None] = mapped_column(Text)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.telegram_id"), index=True)
    title: Mapped[str] = mapped_column(Text)
    short_title: Mapped[str | None] = mapped_column(Text)
    status: Mapped[TaskStatus] = mapped_column(
        _task_status_type("task_status"),
        server_default=TaskStatus.NEW.value,
    )
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TaskEvent(Base):
    __tablename__ = "task_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id"), index=True)
    old_status: Mapped[TaskStatus | None] = mapped_column(
        _task_status_type("task_event_old_status")
    )
    new_status: Mapped[TaskStatus] = mapped_column(
        _task_status_type("task_event_new_status")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Delivery(Base):
    __tablename__ = "deliveries"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.telegram_id", ondelete="CASCADE"), primary_key=True
    )
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class TaskComment(Base):
    __tablename__ = "task_comments"
    __table_args__ = (UniqueConstraint("task_id", "message_id", name="uq_task_comments_message"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LlmRequest(Base):
    __tablename__ = "llm_requests"
    __table_args__ = (
        CheckConstraint("duration_ms >= 0", name="ck_llm_requests_duration"),
        CheckConstraint("status IN ('success', 'error')", name="ck_llm_requests_status"),
        CheckConstraint("input_kind IN ('text', 'voice')", name="ck_llm_requests_input_kind"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.telegram_id", ondelete="CASCADE"), index=True)
    model: Mapped[str] = mapped_column(Text)
    input_kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    duration_ms: Mapped[int] = mapped_column(Integer)
    error_type: Mapped[str | None] = mapped_column(Text)
    request_text: Mapped[str | None] = mapped_column(Text)
    result_text: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Team(Base):
    __tablename__ = "teams"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    name: Mapped[str] = mapped_column(Text)
    owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.telegram_id", ondelete="CASCADE"), index=True
    )
    password_hash: Mapped[str | None] = mapped_column(Text)
    require_last_name: Mapped[bool] = mapped_column(Boolean, server_default="false")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class TeamMember(Base):
    __tablename__ = "team_members"
    __table_args__ = (
        CheckConstraint("role IN ('admin', 'member')", name="ck_team_members_role"),
    )
    team_id: Mapped[int] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.telegram_id", ondelete="CASCADE"), primary_key=True
    )
    role: Mapped[str] = mapped_column(Text, server_default="member")
    first_name: Mapped[str | None] = mapped_column(Text)
    last_name: Mapped[str | None] = mapped_column(Text)
    position: Mapped[str | None] = mapped_column(Text)


class AssignmentStatus(StrEnum):
    SENT = "sent"
    READ = "read"
    ACCEPTED = "accepted"
    IN_PROGRESS = "in_progress"
    SUBMITTED = "submitted"
    REVISION = "revision"
    COMPLETED = "completed"
    DECLINED = "declined"
    CANCELLED = "cancelled"


class Assignment(Base):
    __tablename__ = "task_assignments"
    __table_args__ = (
        UniqueConstraint("issuer_id", "creation_key", name="uq_assignment_creation"),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    team_id: Mapped[int] = mapped_column(
        ForeignKey("teams.id", ondelete="CASCADE"), index=True
    )
    issuer_id: Mapped[int] = mapped_column(
        ForeignKey("users.telegram_id", ondelete="CASCADE"), index=True
    )
    assignee_id: Mapped[int] = mapped_column(
        ForeignKey("users.telegram_id", ondelete="CASCADE"), index=True
    )
    task_id: Mapped[int | None] = mapped_column(
        ForeignKey("tasks.id", ondelete="SET NULL")
    )
    title: Mapped[str] = mapped_column(Text)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    creation_key: Mapped[str | None] = mapped_column(Text)
    status: Mapped[AssignmentStatus] = mapped_column(
        Enum(
            AssignmentStatus,
            native_enum=False,
            create_constraint=True,
            name="assignment_status",
            values_callable=lambda values: [value.value for value in values],
        ),
        server_default=AssignmentStatus.SENT.value,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AssignmentMessage(Base):
    __tablename__ = "assignment_messages"
    __table_args__ = (
        UniqueConstraint(
            "assignment_id", "author_id", "message_id", name="uq_assignment_message"
        ),
    )
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    assignment_id: Mapped[int] = mapped_column(
        ForeignKey("task_assignments.id", ondelete="CASCADE"), index=True
    )
    author_id: Mapped[int] = mapped_column(
        ForeignKey("users.telegram_id", ondelete="CASCADE")
    )
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class AssignmentEvent(Base):
    __tablename__ = "assignment_events"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    assignment_id: Mapped[int] = mapped_column(
        ForeignKey("task_assignments.id", ondelete="CASCADE"), index=True
    )
    actor_id: Mapped[int] = mapped_column(
        ForeignKey("users.telegram_id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.telegram_id", ondelete="CASCADE"), index=True
    )
    assignment_id: Mapped[int] = mapped_column(
        ForeignKey("task_assignments.id", ondelete="CASCADE")
    )
    body: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text, server_default="general")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_type: Mapped[str | None] = mapped_column(Text)


class AppSetting(Base):
    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class AdminAudit(Base):
    __tablename__ = "admin_audit"
    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    actor: Mapped[str] = mapped_column(Text)
    action: Mapped[str] = mapped_column(Text)
    target: Mapped[str] = mapped_column(Text)
    details: Mapped[str] = mapped_column(Text, server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
