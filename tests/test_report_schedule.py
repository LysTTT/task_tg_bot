from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from bot.report_schedule import report_date


def test_late_report_uses_previous_local_day_and_excludes_end_of_window():
    zone = ZoneInfo("Asia/Tokyo")
    clock = time(23, 55)
    grace = timedelta(minutes=30)
    start = datetime(2026, 12, 31, 14, 55, tzinfo=UTC)
    for minutes in (0, 10, 29):
        assert report_date(start + timedelta(minutes=minutes), zone, clock, grace) == date(2026, 12, 31)
    assert report_date(start + grace, zone, clock, grace) is None
    assert report_date(start - timedelta(seconds=1), zone, clock, grace) is None


def test_grace_uses_elapsed_minutes_across_clock_change():
    zone = ZoneInfo("Europe/Berlin")
    now = datetime(2027, 3, 28, 1, 5, tzinfo=UTC)
    assert report_date(now, zone, time(1, 55), timedelta(minutes=15)) == date(2027, 3, 28)
