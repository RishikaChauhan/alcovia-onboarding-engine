"""Admin-editable business rules. Defaults live here; anything the admin saves
is stored in the `settings` table and deep-merged over the defaults."""
import copy

from sqlalchemy.orm import Session

from app import clock
from app.models import Setting

DEFAULTS: dict = {
    "timezone": "Asia/Kolkata",
    "quiet_hours": {"window_start": "08:00", "window_end": "20:00"},
    "reminders": {
        # 4h inside a 12h window = at most 3 nudges a day.
        "interval_hours": 4,
        # After 3 unanswered reminders (~1 working day) a human should call.
        "escalate_after": 3,
        # After 6 (~2 working days) automated nagging stops: more messages hurt
        # trust and WhatsApp sender quality; the CRO owns it from here.
        "max_reminders": 6,
        # Any non-active student sitting in one stage this long is "stuck".
        "stuck_after_hours": 48,
    },
    "links": {"form_ttl_hours": 168, "app_ttl_hours": 336},
    "retries": {"max_attempts": 3, "backoff_minutes": [1, 5, 15]},
    # Each role gets one or more "lanes"; a lane is a fallback chain.
    # Parent: phone lane (WhatsApp, then SMS) AND an email lane, in parallel.
    "delivery": {
        "parent": [["whatsapp", "sms"], ["email"]],
        "student": [["whatsapp", "sms"]],
        "cro": [["email", "whatsapp"]],
    },
    "engagement": {
        "enabled": True,
        "log_check_time": "17:00",          # IST: nudge student if no log yet today
        "parent_nudge_delay_hours": 2,      # then nudge parent if still missing
        "inactivity_escalate_days": 3,      # consecutive missed days -> CRO
        "session_reminder_minutes_before": 60,
        "session_grace_minutes": 30,
    },
    "simulation": {
        # Mock-provider failure switches (for demoing retries/fallbacks).
        "outage": {"whatsapp": False, "sms": False, "email": False},
        "flaky_rate": 0.0,
    },
    "templates": {
        "parent_form_link": {
            "subject": "Welcome to Alcovia - complete {student_first_name}'s onboarding",
            "body": "Hi {parent_name}, welcome to Alcovia! Please fill {student_first_name}'s onboarding form (takes 3 min): {form_link}\nYour CRO is {cro_name} ({cro_phone}).",
        },
        "parent_form_reminder": {
            "subject": "Reminder: {student_first_name}'s Alcovia onboarding form",
            "body": "Hi {parent_name}, a gentle reminder to complete {student_first_name}'s onboarding form: {form_link}\nNeed help? Call {cro_name} at {cro_phone}.",
        },
        "cro_new_student": {
            "subject": "New student in onboarding: {student_name}",
            "body": "{student_name} (parent {parent_name}, {parent_phone}) entered onboarding via {source}. Form link sent.",
        },
        "cro_form_reminder": {
            "subject": "Reminder #{reminder_no}: {student_name} form pending",
            "body": "Parent {parent_name} ({parent_phone}) has not completed the form for {student_name}. Reminder #{reminder_no} sent.",
        },
        "app_link": {
            "subject": "Install the Alcovia app for {student_first_name}",
            "body": "Thanks {parent_name}! Install the Alcovia app and log in with this link: {app_link}",
        },
        "app_link_student": {
            "subject": "Your Alcovia app is ready",
            "body": "Hi {student_first_name}! Install the Alcovia app and log in here: {app_link}",
        },
        "app_link_reminder": {
            "subject": "Reminder: install the Alcovia app",
            "body": "Hi {parent_name}, {student_first_name} hasn't logged into the Alcovia app yet. Install & log in: {app_link}",
        },
        "app_link_reminder_student": {
            "subject": "Reminder: log in to Alcovia",
            "body": "Hi {student_first_name}, your mentor is waiting! Log in to Alcovia: {app_link}",
        },
        "cro_app_reminder": {
            "subject": "Reminder #{reminder_no}: {student_name} not logged in",
            "body": "{student_name} has not logged into the app yet. Reminder #{reminder_no} sent to parent/student.",
        },
        "cro_escalation": {
            "subject": "ACTION: call {parent_name} about {student_name}",
            "body": "{student_name} has been in {stage} for {hours_in_stage}h with {reminder_no} reminders unanswered. Please call {parent_name} at {parent_phone}.",
        },
        "cro_stalled": {
            "subject": "STALLED: automated reminders stopped for {student_name}",
            "body": "Automated reminders for {student_name} stopped after {reminder_no} attempts in {stage}. Resolve manually and use 'Resume' in the admin panel to restart.",
        },
        "cro_delivery_failed": {
            "subject": "Could not reach {recipient_role} of {student_name}",
            "body": "All channels failed for '{failed_step}' to {student_name}'s {recipient_role} ({failed_address}): {failed_error}. Please verify contact details.",
        },
        "cro_onboarded": {
            "subject": "{student_name} completed onboarding",
            "body": "{student_name} finished in-app onboarding and is now active.",
        },
        "study_log_nudge_student": {
            "subject": "Log today's study",
            "body": "Hi {student_first_name}, you haven't logged today's study yet. Takes 1 minute in the Alcovia app!",
        },
        "study_log_nudge_parent": {
            "subject": "{student_first_name} hasn't logged study today",
            "body": "Hi {parent_name}, {student_first_name} hasn't submitted today's study log yet. A gentle nudge helps!",
        },
        "cro_inactivity": {
            "subject": "Inactive: {student_name} ({missed_days} days)",
            "body": "{student_name} has missed {missed_days} consecutive study logs. Last log: {last_log_date}. Missed sessions (30d): {missed_sessions}. Last activity: {last_activity}. Please reach out.",
        },
        "session_reminder_student": {
            "subject": "Your {session_kind} session is coming up",
            "body": "Hi {student_first_name}, your {session_kind} session '{session_title}' starts at {session_time} IST.",
        },
        "session_missed_student": {
            "subject": "You missed your {session_kind} session",
            "body": "Hi {student_first_name}, you missed '{session_title}' at {session_time} IST. Reply to reschedule.",
        },
        "session_missed_parent": {
            "subject": "{student_first_name} missed a {session_kind} session",
            "body": "Hi {parent_name}, {student_first_name} missed '{session_title}' scheduled at {session_time} IST.",
        },
        "session_missed_cro": {
            "subject": "Missed session: {student_name}",
            "body": "{student_name} missed '{session_title}' ({session_kind}) at {session_time} IST. Student and parent notified.",
        },
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


EDITABLE_KEYS = [k for k in DEFAULTS]


def get_all(session: Session) -> dict:
    rows = {r.key: r.value for r in session.query(Setting).filter(Setting.key.in_(EDITABLE_KEYS))}
    return _deep_merge(DEFAULTS, rows)


def put(session: Session, key: str, value) -> None:
    if key not in EDITABLE_KEYS:
        raise KeyError(key)
    row = session.get(Setting, key)
    if row is None:
        session.add(Setting(key=key, value=value, updated_at=clock.now()))
    else:
        row.value = value
        row.updated_at = clock.now()


def validate(cfg: dict) -> list[str]:
    errs = []
    qh = cfg["quiet_hours"]
    try:
        s, e = qh["window_start"], qh["window_end"]
        sh, sm = map(int, s.split(":"))
        eh, em = map(int, e.split(":"))
        if not (0 <= sh < 24 and 0 <= eh <= 24 and 0 <= sm < 60 and 0 <= em < 60):
            errs.append("quiet hours: invalid time")
        if (sh, sm) >= (eh, em):
            errs.append("quiet hours: window_start must be before window_end")
    except Exception:
        errs.append("quiet hours: use HH:MM")
    r = cfg["reminders"]
    if not (0.25 <= float(r["interval_hours"]) <= 72):
        errs.append("reminders.interval_hours must be between 0.25 and 72")
    if not (1 <= int(r["max_reminders"]) <= 30):
        errs.append("reminders.max_reminders must be between 1 and 30")
    if not (1 <= int(r["escalate_after"]) <= int(r["max_reminders"])):
        errs.append("reminders.escalate_after must be between 1 and max_reminders")
    for role, lanes in cfg["delivery"].items():
        for lane in lanes:
            for ch in lane:
                if ch not in ("whatsapp", "sms", "email"):
                    errs.append(f"delivery.{role}: unknown channel {ch}")
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(cfg["timezone"])
    except Exception:
        errs.append("timezone: unknown IANA zone")
    return errs
