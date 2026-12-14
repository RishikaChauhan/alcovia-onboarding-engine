"""Durable job queue on the main database (no extra infra).

* enqueue() is called inside the caller's transaction, so "student moved to
  stage X" and "reminder scheduled" commit together or not at all.
* dedupe_key is UNIQUE: scheduling the same reminder twice is a no-op.
* Claiming is a conditional UPDATE (pending & due, or running with an expired
  lease). Safe with many workers; on Postgres add SKIP LOCKED for throughput.
* If the process dies mid-job the lease expires and another run picks it up.
  Handlers are written to be re-runnable (they check state before acting).
"""
import logging
import threading
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import clock, config
from app.db import SessionLocal, engine
from app.models import Job

log = logging.getLogger("jobs")

# One process-wide lock so the background worker and an admin "fast-forward"
# never run jobs at the same time inside this process.
LOCK = threading.RLock()
HANDLERS: dict[str, Callable[[Session, Job], datetime | None]] = {}


def handler(kind: str):
    def deco(fn):
        HANDLERS[kind] = fn
        return fn
    return deco


def enqueue(session: Session, kind: str, run_at: datetime, *, student_id: int | None = None,
            payload: dict | None = None, dedupe_key: str | None = None, max_attempts: int = 5) -> Job:
    if dedupe_key:
        existing = session.scalars(select(Job).where(Job.dedupe_key == dedupe_key)).first()
        if existing:
            return existing
    job = Job(kind=kind, student_id=student_id, run_at=run_at, payload=payload or {},
              dedupe_key=dedupe_key, max_attempts=max_attempts, status="pending", created_at=clock.now())
    try:
        with session.begin_nested():
            session.add(job)
    except IntegrityError:  # raced with another writer on dedupe_key
        return session.scalars(select(Job).where(Job.dedupe_key == dedupe_key)).one()
    return job


def cancel_pending(session: Session, student_id: int, kinds: list[str]) -> int:
    res = session.execute(update(Job).where(
        Job.student_id == student_id, Job.kind.in_(kinds), Job.status == "pending"
    ).values(status="cancelled", finished_at=clock.now()))
    return res.rowcount or 0


def _due_clause(now: datetime):
    return or_(and_(Job.status == "pending", Job.run_at <= now),
               and_(Job.status == "running", Job.locked_until < now))


def _claim(job_id: int, now: datetime) -> bool:
    with engine.begin() as conn:
        res = conn.execute(update(Job).where(Job.id == job_id, _due_clause(now)).values(
            status="running", locked_until=now + timedelta(seconds=config.JOB_LEASE_SECONDS)))
        return res.rowcount == 1


def _execute(job_id: int) -> None:
    s = SessionLocal()
    try:
        job = s.get(Job, job_id)
        fn = HANDLERS[job.kind]
        reschedule_at = fn(s, job)
        job = s.get(Job, job_id)
        if reschedule_at is not None:
            job.status, job.run_at, job.locked_until = "pending", reschedule_at, None
        else:
            job.status, job.finished_at, job.locked_until = "done", clock.now(), None
        s.commit()
    except Exception as e:  # noqa: BLE001 - every failure is recorded, never swallowed
        s.rollback()
        log.exception("job %s failed", job_id)
        with SessionLocal() as s2:
            job = s2.get(Job, job_id)
            job.attempts += 1
            job.last_error = f"{type(e).__name__}: {e}"[:2000]
            job.locked_until = None
            if job.attempts >= job.max_attempts:
                job.status, job.finished_at = "failed", clock.now()  # surfaces in Needs Attention
            else:
                job.status = "pending"
                job.run_at = clock.now() + timedelta(minutes=2 ** job.attempts)
            s2.commit()
    finally:
        s.close()


def run_due_jobs(limit: int = 500) -> int:
    now = clock.now()
    with SessionLocal() as s:
        ids = s.scalars(select(Job.id).where(_due_clause(now)).order_by(Job.run_at, Job.id).limit(limit)).all()
    ran = 0
    for job_id in ids:
        if _claim(job_id, now):
            _execute(job_id)
            ran += 1
    return ran


def next_due_at() -> datetime | None:
    with SessionLocal() as s:
        return s.scalar(select(func.min(Job.run_at)).where(Job.status == "pending"))


def advance(seconds: float) -> dict:
    """Fast-forward: walk the clock job-by-job up to the target so every job
    runs at (virtually) its own scheduled time, exactly as in real life."""
    with LOCK:
        target = clock.now() + timedelta(seconds=seconds)
        ran = 0
        for _ in range(20000):
            nxt = next_due_at()
            if nxt is None or nxt > target:
                break
            if nxt > clock.now():
                clock.set_now(nxt)
            n = run_due_jobs()
            ran += n
            if n == 0 and (next_due_at() or target) <= clock.now():
                break  # nothing claimable; avoid spinning
        clock.set_now(target)
        ran += run_due_jobs()
        return {"now": clock.now().isoformat(), "jobs_run": ran}


class Worker:
    def __init__(self):
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self):
        self._thread = threading.Thread(target=self._loop, name="job-worker", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self):
        while not self._stop.is_set():
            try:
                with LOCK:
                    run_due_jobs()
            except Exception:  # noqa: BLE001
                log.exception("worker tick failed")
            self._stop.wait(config.WORKER_POLL_SECONDS)
