"""Virtual clock. now() = real UTC time + an offset that the admin can push
forward ("fast-forward") to demo reminders without waiting. The offset is
persisted so a restart keeps the simulated time. Time only moves forward."""
import threading
from datetime import datetime, timedelta, timezone

_lock = threading.Lock()
_offset = timedelta(0)


def real_now() -> datetime:
    return datetime.now(timezone.utc)


def now() -> datetime:
    return real_now() + _offset


def offset_seconds() -> float:
    return _offset.total_seconds()


def load(seconds: float) -> None:
    global _offset
    with _lock:
        _offset = timedelta(seconds=seconds)


def set_now(target: datetime) -> None:
    """Move the virtual clock to `target` (never backwards) and persist it."""
    global _offset
    with _lock:
        new_offset = target - real_now()
        if new_offset > _offset:
            _offset = new_offset
    _persist()


def _persist() -> None:
    from app.db import session_scope
    from app.models import Setting

    with session_scope() as s:
        row = s.get(Setting, "clock_offset_seconds")
        if row is None:
            s.add(Setting(key="clock_offset_seconds", value=offset_seconds(), updated_at=real_now()))
        else:
            row.value = offset_seconds()
            row.updated_at = real_now()
