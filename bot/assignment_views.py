from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from core.models import AssignmentStatus
from core.services.teams import CLOSED


def assignment_keyboard(item, user_id):
    def button(label, action):
        return InlineKeyboardButton(
            text=label, callback_data=f"assignment:{item.id}:{action}:1"
        )

    rows = []
    if user_id == item.assignee_id:
        if item.status in (AssignmentStatus.SENT, AssignmentStatus.READ):
            rows.append(
                [button("Принять", "accepted"), button("Отклонить", "declined")]
            )
        if item.status in (AssignmentStatus.ACCEPTED, AssignmentStatus.REVISION):
            rows.append([button("В работу", "in_progress")])
        if item.status in (
            AssignmentStatus.ACCEPTED,
            AssignmentStatus.IN_PROGRESS,
            AssignmentStatus.REVISION,
        ):
            rows.append([button("Сдать результат", "submitted")])
    if user_id == item.issuer_id:
        if item.status == AssignmentStatus.SUBMITTED:
            rows.append(
                [
                    button("Принять работу", "completed"),
                    button("На доработку", "revision"),
                ]
            )
        if item.status not in CLOSED:
            rows.append([button("Отменить поручение", "cancelled")])
    if user_id in (item.issuer_id, item.assignee_id):
        rows.append([button("Написать сообщение", "message")])
    rows.append([button("История обсуждения", "history")])
    return InlineKeyboardMarkup(inline_keyboard=rows)
