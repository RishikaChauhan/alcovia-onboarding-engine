"""Send-window logic. All math happens in the configured timezone (IST by
default) via zoneinfo, so the server's own TZ never matters. Input and output
are tz-aware UTC datetimes."""
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


def _parse(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


def next_allowed(at: datetime, window_start: str = "08:00", window_end: str = "20:00",
                 tz: str = "Asia/Kolkata") -> datetime:
    """Earliest moment >= `at` that falls inside [window_start, window_end) local time.
    A reminder due at 22:00 IST returns 08:00 IST the next day; never skipped."""
    zone = ZoneInfo(tz)
    local = at.astimezone(zone)
    start, end = _parse(window_start), _parse(window_end)
    today_start = datetime.combine(local.date(), start, tzinfo=zone)
    today_end = datetime.combine(local.date(), end, tzinfo=zone)
    if today_start <= local < today_end:
        return at
    if local < today_start:
        return today_start.astimezone(timezone.utc)
    tomorrow_start = datetime.combine(local.date() + timedelta(days=1), start, tzinfo=zone)
    return tomorrow_start.astimezone(timezone.utc)


def is_allowed(at: datetime, window_start: str = "08:00", window_end: str = "20:00",
               tz: str = "Asia/Kolkata") -> bool:
    return next_allowed(at, window_start, window_end, tz) == at


def local_date(at: datetime, tz: str = "Asia/Kolkata") -> str:
    return at.astimezone(ZoneInfo(tz)).date().isoformat()


def at_local_time(date_iso: str, hhmm: str, tz: str = "Asia/Kolkata") -> datetime:
    d = datetime.fromisoformat(date_iso).date()
    return datetime.combine(d, _parse(hhmm), tzinfo=ZoneInfo(tz)).astimezone(timezone.utc)
