from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.quiet_hours import next_allowed

IST = ZoneInfo("Asia/Kolkata")


def ist(text):
    return datetime.fromisoformat(text).replace(tzinfo=IST).astimezone(timezone.utc)


def test_inside_window_unchanged():
    assert next_allowed(ist("2026-12-15 12:00")) == ist("2026-12-15 12:00")


def test_10pm_pushed_to_8am_next_day():
    assert next_allowed(ist("2026-12-15 22:00")) == ist("2026-12-16 08:00")


def test_early_morning_pushed_to_8am_same_day():
    assert next_allowed(ist("2026-12-16 03:30")) == ist("2026-12-16 08:00")


def test_window_end_is_exclusive():
    assert next_allowed(ist("2026-12-15 20:00")) == ist("2026-12-16 08:00")
    assert next_allowed(ist("2026-12-15 19:59")) == ist("2026-12-15 19:59")


def test_independent_of_input_timezone():
    # 16:30 UTC == 22:00 IST, regardless of where the server runs.
    at = datetime(2026, 12, 15, 16, 30, tzinfo=timezone.utc)
    assert next_allowed(at) == ist("2026-12-16 08:00")
    ny = at.astimezone(ZoneInfo("America/New_York"))
    assert next_allowed(ny) == ist("2026-12-16 08:00")
