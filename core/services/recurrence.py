from calendar import monthrange
from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

from core.models import Recurrence


def next_occurrence(
    due_at: datetime, rule: Recurrence, zone: ZoneInfo, *,
    month_day: int, local_time: time, now: datetime,
) -> datetime:
    base = due_at.astimezone(zone)
    today = now.astimezone(zone)
    if rule == Recurrence.MONTHLY:
        months = max(1, (today.year - base.year) * 12 + today.month - base.month)
        month_index = base.year * 12 + base.month - 1 + months

        def monthly_date(index: int) -> datetime:
            year, month = divmod(index, 12)
            month += 1
            day = min(month_day, monthrange(year, month)[1])
            target = base.date().replace(year=year, month=month, day=day)
            return datetime.combine(target, local_time, zone)

        candidate = monthly_date(month_index)
        if candidate.astimezone(UTC) <= now:
            candidate = monthly_date(month_index + 1)
    else:
        days = 7 if rule == Recurrence.WEEKLY else 1
        steps = max(1, (today.date() - base.date()).days // days)
        date = base.date() + timedelta(days=days * steps)
        candidate = datetime.combine(date, local_time, zone)
        if candidate.astimezone(UTC) <= now:
            candidate += timedelta(days=days)
    return candidate.astimezone(UTC)
