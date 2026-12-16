from datetime import UTC, datetime, time
from zoneinfo import ZoneInfo

import pytest

from core.models import Recurrence
from core.services.recurrence import next_occurrence


@pytest.mark.parametrize("rule,due,now,day,clock,expected", [
    (Recurrence.MONTHLY, "2027-01-31T09:00:00+03:00", "2027-01-31T09:00:00+03:00", 31, time(9), "2027-02-28T09:00:00+03:00"),
    (Recurrence.MONTHLY, "2027-02-28T09:00:00+03:00", "2027-02-28T09:00:00+03:00", 31, time(9), "2027-03-31T09:00:00+03:00"),
    (Recurrence.MONTHLY, "2028-01-31T09:00:00+03:00", "2028-01-31T09:00:00+03:00", 31, time(9), "2028-02-29T09:00:00+03:00"),
    (Recurrence.DAILY, "2026-01-01T09:00:00+03:00", "2026-12-14T10:00:00+03:00", 1, time(9), "2026-12-15T09:00:00+03:00"),
    (Recurrence.WEEKLY, "2026-12-07T09:00:00+03:00", "2026-12-14T08:00:00+03:00", 7, time(9), "2026-12-14T09:00:00+03:00"),
])
def test_next_occurrence_skips_missed_dates_and_preserves_month_anchor(rule, due, now, day, clock, expected):
    assert next_occurrence(datetime.fromisoformat(due), rule, ZoneInfo("Europe/Moscow"),
        month_day=day, local_time=clock, now=datetime.fromisoformat(now)) == datetime.fromisoformat(expected)


def test_daily_time_recovers_after_spring_clock_change():
    zone = ZoneInfo("Europe/Berlin")
    first = next_occurrence(datetime(2027, 3, 27, 2, 30, tzinfo=zone), Recurrence.DAILY,
        zone, month_day=27, local_time=time(2, 30), now=datetime(2027, 3, 27, 8, tzinfo=zone))
    assert first.astimezone(zone).hour == 3
    second = next_occurrence(first, Recurrence.DAILY, zone, month_day=27,
        local_time=time(2, 30), now=first)
    assert second.astimezone(zone) == datetime(2027, 3, 29, 2, 30, tzinfo=zone)
    assert second.tzinfo == UTC


def test_monthly_draft_keeps_day_missing_in_first_month():
    from core.services.gemini import TaskDraft
    draft = TaskDraft.model_validate_json(
        '{"kind":"task","title":"Оплатить счёт","due_at":"2027-02-28T09:00:00+03:00",'
        '"recurrence":"monthly","recurrence_day":31}'
    )
    assert draft.recurrence_day == 31
    result = next_occurrence(draft.due_at, Recurrence.MONTHLY, ZoneInfo("Europe/Moscow"),
        month_day=draft.recurrence_day, local_time=time(9), now=draft.due_at)
    assert result == datetime(2027, 3, 31, 9, tzinfo=ZoneInfo("Europe/Moscow"))


def test_monthly_catch_up_preserves_full_local_time():
    zone = ZoneInfo("Europe/Moscow")
    clock = time(9, 0, 0, 123456)
    result = next_occurrence(
        datetime(2027, 1, 31, 9, tzinfo=zone), Recurrence.MONTHLY, zone,
        month_day=31, local_time=clock, now=datetime(2027, 2, 28, 10, tzinfo=zone),
    )
    assert result == datetime(2027, 3, 31, 9, 0, 0, 123456, tzinfo=zone)
