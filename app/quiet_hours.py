# send window checks, done in IST (config timezone) so server tz doesn't matter
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo


def _parse(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


def next_allowed(at: datetime, window_start: str = "08:00", window_end: str = "20:00",
                 tz: str = "Asia/Kolkata") -> datetime:
    # next time >= at that's inside the send window (22:00 -> 08:00 next day)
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
