import os
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["WORKER_ENABLED"] = "0"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import clock  # noqa: E402
from app.db import Base, engine, session_scope  # noqa: E402
from app.main import app, init_db  # noqa: E402

IST = ZoneInfo("Asia/Kolkata")


def set_ist(text: str) -> None:
    """Put the virtual clock at an exact IST wall time, e.g. '2026-12-15 17:00'."""
    target = datetime.fromisoformat(text).replace(tzinfo=IST)
    clock.load((target - clock.real_now()).total_seconds())


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(engine)
    init_db()
    clock.load(0)
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        c.headers["X-Admin-Token"] = "admin"
        yield c


@pytest.fixture
def db():
    with session_scope() as s:
        yield s
