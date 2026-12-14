"""Stage 6: ongoing monitoring & nudges (same jobs/outbox/quiet-hours rails).

* Daily study log: at log_check_time IST, if no log today -> nudge student;
  parent_nudge_delay_hours later, if still none -> nudge parent.
* N consecutive missed days -> escalate to CRO with context (once per streak).
* Mentor/class session: reminder before; if not attended by start+grace ->
  mark missed and notify student, parent and CRO.
"""
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import clock, jobs, settings_store
from app.models import MentorSession, Stage, Student, StudyLog
from app.notify import dispatch, timeline
from app.quiet_hours import at_local_time, local_date


def _end_of_local_day(date_iso: str, tz: str) -> datetime:
    return at_local_time(date_iso, "23:59", tz)


def schedule_next_check(session: Session, s: Student, after: datetime | None = None) -> None:
    cfg = settings_store.get_all(session)
    e, tz = cfg["engagement"], cfg["timezone"]
    after = after or clock.now()
    date = local_date(after, tz)
    run_at = at_local_time(date, e["log_check_time"], tz)
    if run_at <= after:
        date = local_date(after + timedelta(days=1), tz)
        run_at = at_local_time(date, e["log_check_time"], tz)
    jobs.enqueue(session, "engagement_check", run_at, student_id=s.id, payload={"date": date},
                 dedupe_key=f"engage:{s.id}:{date}")


def _logged(session: Session, s: Student, date: str) -> bool:
    return session.scalar(select(func.count(StudyLog.id)).where(
        StudyLog.student_id == s.id, StudyLog.log_date == date)) > 0


@jobs.handler("engagement_check")
def handle_engagement_check(session: Session, job) -> None:
    s = session.get(Student, job.student_id)
    cfg = settings_store.get_all(session)
    e, tz = cfg["engagement"], cfg["timezone"]
    date = job.payload["date"]
    if s.stage != Stage.ACTIVE:
        return None
    schedule_next_check(session, s, after=at_local_time(date, "23:59", tz))  # keep the daily chain alive
    if s.paused or not e["enabled"] or _logged(session, s, date):
        return None
    s.missed_log_streak += 1
    expires = _end_of_local_day(date, tz)
    dispatch(session, s, "student", "study_log_nudge_student", f"lognudge:{s.id}:{date}", {},
             step="study_log_nudge", expires_at=expires)
    jobs.enqueue(session, "parent_log_nudge", clock.now() + timedelta(hours=float(e["parent_nudge_delay_hours"])),
                 student_id=s.id, payload={"date": date}, dedupe_key=f"lognudge-parent:{s.id}:{date}")
    timeline(session, s.id, "engagement", f"No study log for {date} (streak {s.missed_log_streak}); student nudged")
    if s.missed_log_streak == int(e["inactivity_escalate_days"]):
        last = session.scalar(select(func.max(StudyLog.log_date)).where(StudyLog.student_id == s.id))
        missed = session.scalar(select(func.count(MentorSession.id)).where(
            MentorSession.student_id == s.id, MentorSession.status == "missed",
            MentorSession.scheduled_at > clock.now() - timedelta(days=30)))
        s.escalation_level = max(s.escalation_level, 1)
        dispatch(session, s, "cro", "cro_inactivity", f"inactive:{s.id}:{date}",
                 {"missed_days": s.missed_log_streak, "last_log_date": last or "never",
                  "missed_sessions": missed,
                  "last_activity": s.last_activity_at.isoformat() if s.last_activity_at else "never"},
                 step="inactivity_escalation")
        timeline(session, s.id, "escalation", f"Inactive {s.missed_log_streak} days -> escalated to CRO")
    return None


@jobs.handler("parent_log_nudge")
def handle_parent_log_nudge(session: Session, job) -> None:
    s = session.get(Student, job.student_id)
    cfg = settings_store.get_all(session)
    date = job.payload["date"]
    if s.stage != Stage.ACTIVE or s.paused or _logged(session, s, date):
        return None
    dispatch(session, s, "parent", "study_log_nudge_parent", f"lognudge:{s.id}:{date}", {},
             step="study_log_nudge_parent", expires_at=_end_of_local_day(date, cfg["timezone"]))
    return None


def submit_study_log(session: Session, s: Student, note: str | None) -> StudyLog:
    cfg = settings_store.get_all(session)
    date = local_date(clock.now(), cfg["timezone"])
    row = session.scalars(select(StudyLog).where(StudyLog.student_id == s.id, StudyLog.log_date == date)).first()
    if row is None:
        row = StudyLog(student_id=s.id, log_date=date, note=note, created_at=clock.now())
        session.add(row)
        timeline(session, s.id, "study_log", f"Study log submitted for {date}")
    s.missed_log_streak = 0
    if s.escalation_level and s.stage == Stage.ACTIVE:
        s.escalation_level = 0
    s.last_activity_at = clock.now()
    return row


# ---------------------------------------------------------------- sessions

def _fmt_local(dt: datetime, tz: str) -> str:
    from zoneinfo import ZoneInfo
    return dt.astimezone(ZoneInfo(tz)).strftime("%d %b %H:%M")


def create_session(session: Session, s: Student, kind: str, title: str, scheduled_at: datetime) -> MentorSession:
    cfg = settings_store.get_all(session)
    e = cfg["engagement"]
    ms = MentorSession(student_id=s.id, kind=kind, title=title, scheduled_at=scheduled_at, created_at=clock.now())
    session.add(ms)
    session.flush()
    remind_at = scheduled_at - timedelta(minutes=int(e["session_reminder_minutes_before"]))
    if remind_at > clock.now():
        jobs.enqueue(session, "session_reminder", remind_at, student_id=s.id, payload={"session_id": ms.id},
                     dedupe_key=f"sessrem:{ms.id}")
    jobs.enqueue(session, "session_check", scheduled_at + timedelta(minutes=int(e["session_grace_minutes"])),
                 student_id=s.id, payload={"session_id": ms.id}, dedupe_key=f"sesscheck:{ms.id}")
    timeline(session, s.id, "session_scheduled", f"{kind} session '{title}' scheduled")
    return ms


def _session_ctx(ms: MentorSession, tz: str) -> dict:
    return {"session_kind": ms.kind, "session_title": ms.title, "session_time": _fmt_local(ms.scheduled_at, tz)}


@jobs.handler("session_reminder")
def handle_session_reminder(session: Session, job) -> None:
    ms = session.get(MentorSession, job.payload["session_id"])
    s = session.get(Student, ms.student_id)
    cfg = settings_store.get_all(session)
    if ms.status != "scheduled" or s.paused:
        return None
    # expires_at: a reminder pushed past the start by quiet hours is useless.
    dispatch(session, s, "student", "session_reminder_student", f"sessrem:{ms.id}", _session_ctx(ms, cfg["timezone"]),
             step="session_reminder", expires_at=ms.scheduled_at)
    return None


@jobs.handler("session_check")
def handle_session_check(session: Session, job) -> None:
    ms = session.get(MentorSession, job.payload["session_id"])
    s = session.get(Student, ms.student_id)
    cfg = settings_store.get_all(session)
    if ms.status != "scheduled":
        return None
    ms.status = "missed"
    timeline(session, s.id, "session_missed", f"{ms.kind} session '{ms.title}' missed")
    if s.paused:
        return None
    ctx = _session_ctx(ms, cfg["timezone"])
    for role in ("student", "parent", "cro"):
        dispatch(session, s, role, f"session_missed_{role}", f"sessmissed:{ms.id}", ctx, step="session_missed")
    return None


def join_session(session: Session, s: Student, session_id: int) -> MentorSession:
    from app.pipeline import PipelineError
    ms = session.get(MentorSession, session_id)
    if ms is None or ms.student_id != s.id:
        raise PipelineError("session not found", 404)
    if ms.status != "scheduled":
        raise PipelineError(f"session already {ms.status}", 409)
    ms.status = "attended"
    s.last_activity_at = clock.now()
    timeline(session, s.id, "session_attended", f"Joined {ms.kind} session '{ms.title}'")
    return ms
