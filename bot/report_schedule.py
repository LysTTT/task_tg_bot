from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo


def report_date(now: datetime, zone: ZoneInfo, clock: time, grace: timedelta) -> date | None:
    """Return the scheduled local date, including a late delivery after midnight."""
    today = now.astimezone(zone).date()
    instant = now.astimezone(UTC)
    # The configured grace period is at most 24 hours.
    for day in (today, today - timedelta(days=1)):
        scheduled = datetime.combine(day, clock, zone).astimezone(UTC)
        if scheduled <= instant < scheduled + grace:
            return day
    return None
