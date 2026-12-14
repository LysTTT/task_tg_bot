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
        year, month = divmod(month_index, 12)
        month += 1
        day = min(month_day, monthrange(year, month)[1])
        candidate = datetime.combine(base.date().replace(year=year, month=month, day=day), local_time, zone)
        if candidate.astimezone(UTC) <= now:
            month_index += 1
            year, month = divmod(month_index, 12)
            month += 1
            candidate = datetime(year, month, min(month_day, monthrange(year, month)[1]),
                                 local_time.hour, local_time.minute, local_time.second, tzinfo=zone)
    else:
        days = 7 if rule == Recurrence.WEEKLY else 1
        steps = max(1, (today.date() - base.date()).days // days)
        date = base.date() + timedelta(days=days * steps)
        candidate = datetime.combine(date, local_time, zone)
        if candidate.astimezone(UTC) <= now:
            candidate += timedelta(days=days)
    return candidate.astimezone(UTC)
