"""Stages 1-5: enrollment, stage derivation, reminders/escalation, overrides,
parent form, app login and adaptive onboarding answers."""
import re
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import clock, decision, jobs, settings_store, tokens
from app.models import (AccessToken, Answer, Cro, QuestionTreeVersion, Stage, Student,
                        TriggerEvent)
from app.notify import dispatch, timeline, window_next


class PipelineError(Exception):
    def __init__(self, msg: str, status: int = 400):
        super().__init__(msg)
        self.status = status


# ---------------------------------------------------------------- helpers

def normalize_phone(raw: str | None) -> str | None:
    if not raw:
        return None
    raw = raw.strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 10:
        return "+91" + digits
    if len(digits) == 12 and digits.startswith("91"):
        return "+" + digits
    if raw.startswith("+") and 10 <= len(digits) <= 15:
        return "+" + digits
    raise PipelineError(f"invalid phone number: {raw}", 422)


def _valid_email(e: str | None) -> bool:
    return bool(e and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", e))


def lock_student(session: Session, student_id: int) -> Student:
    """Row lock on Postgres (no-op on SQLite, which serialises writers)."""
    s = session.get(Student, student_id, with_for_update=True)
    if s is None:
        raise PipelineError("student not found", 404)
    return s


def derive_stage(s: Student) -> str:
    """The ONLY place a stage is decided: a pure function of recorded facts."""
    if s.onboarding_completed_at:
        return Stage.ACTIVE
    if s.first_login_at:
        return Stage.IN_APP_ONBOARDING
    if s.form_submitted_at:
        return Stage.AWAITING_APP_LOGIN
    return Stage.AWAITING_PARENT_FORM


def _pick_cro(session: Session) -> Cro:
    load = (select(Cro, func.count(Student.id).label("n"))
            .outerjoin(Student, (Student.cro_id == Cro.id) & (Student.stage != Stage.ACTIVE))
            .where(Cro.active.is_(True)).group_by(Cro.id).order_by("n", Cro.id))
    row = session.execute(load).first()
    if row is None:
        raise PipelineError("no active CRO configured", 500)
    return row[0]


# ---------------------------------------------------------------- Stage 1

def clean_enrollment_data(data: dict) -> dict:
    name = (data.get("student_name") or "").strip()
    parent = (data.get("parent_name") or "").strip()
    email = (data.get("parent_email") or "").strip().lower()
    if not name or not parent:
        raise PipelineError("student_name and parent_name are required", 422)
    if not _valid_email(email):
        raise PipelineError("valid parent_email is required", 422)
    return {"student_name": name, "parent_name": parent, "parent_email": email,
            "parent_phone": normalize_phone(data.get("parent_phone")) or _raise("parent_phone is required"),
            "student_phone": normalize_phone(data.get("student_phone"))}


def _raise(msg):
    raise PipelineError(msg, 422)


def enroll(session: Session, *, source: str, external_id: str, event_type: str, data: dict,
           payload: dict) -> tuple[Student | None, str]:
    """Single entry point for BOTH payment and trial. Returns (student, outcome)
    with outcome in created | duplicate | linked_existing | invalid."""
    now = clock.now()
    prior = session.scalars(select(TriggerEvent).where(
        TriggerEvent.source == source, TriggerEvent.external_id == external_id)).first()
    if prior:
        prior.duplicate_count += 1
        return (session.get(Student, prior.student_id) if prior.student_id else None), "duplicate"

    evt = TriggerEvent(source=source, external_id=external_id, event_type=event_type, status="accepted",
                       payload=payload, received_at=now)
    try:
        clean = clean_enrollment_data(data)
    except PipelineError as e:
        # A paid customer with unusable details must not vanish: record it so
        # it shows up in Needs Attention.
        evt.status, evt.error = "invalid", str(e)
        session.add(evt)
        return None, "invalid"

    try:
        with session.begin_nested():
            session.add(evt)
    except IntegrityError:  # concurrent duplicate delivery won the race
        return None, "duplicate"

    natural_key = f"{clean['parent_phone']}:{clean['student_name'].lower()}"
    student = session.scalars(select(Student).where(Student.natural_key == natural_key)).first()
    if student:
        evt.status, evt.student_id = "linked_existing", student.id
        timeline(session, student.id, "trigger_linked",
                 f"{source} event {external_id} linked to existing student (onboarding not restarted)")
        if source == "payment" and student.source == "trial":
            student.source = "trial->payment"
        return student, "linked_existing"

    student = Student(name=clean["student_name"], parent_name=clean["parent_name"],
                      parent_email=clean["parent_email"], parent_phone=clean["parent_phone"],
                      student_phone=clean["student_phone"], natural_key=natural_key,
                      cro_id=_pick_cro(session).id, source=source, source_ref=external_id,
                      stage=Stage.AWAITING_PARENT_FORM, stage_entered_at=now, enrolled_at=now, created_at=now)
    session.add(student)
    session.flush()
    evt.student_id = student.id
    timeline(session, student.id, "enrolled", f"Entered pipeline via {source} ({external_id}); CRO {student.cro.name}")
    _on_enter_stage(session, student)
    return student, "created"


# ---------------------------------------------------------------- stage engine

def apply_fact(session: Session, student: Student, fact: str) -> bool:
    """Record a fact once (idempotent) and re-derive the stage."""
    if getattr(student, fact) is None:
        setattr(student, fact, clock.now())
    new = derive_stage(student)
    if new == student.stage:
        return False
    old = student.stage
    student.stage, student.stage_entered_at = new, clock.now()
    student.stage_reminders_sent, student.escalation_level = 0, 0
    jobs.cancel_pending(session, student.id, ["reminder"])
    timeline(session, student.id, "stage_change", f"{old} -> {new}", {"from": old, "to": new, "fact": fact})
    _on_enter_stage(session, student)
    return True


def _on_enter_stage(session: Session, s: Student) -> None:
    from app import engagement
    cfg = settings_store.get_all(session)
    if s.stage == Stage.AWAITING_PARENT_FORM:
        raw = tokens.get_or_issue(session, s, "parent_form", cfg["links"]["form_ttl_hours"])
        dispatch(session, s, "parent", "parent_form_link", f"formlink:{s.id}", {"form_link": tokens.form_url(raw)},
                 step="parent_form_link", stage_guard=s.stage)
        dispatch(session, s, "cro", "cro_new_student", f"cronew:{s.id}", {}, step="cro_new_student")
        _schedule_reminder(session, s, 1, window_next(cfg, clock.now()))
    elif s.stage == Stage.AWAITING_APP_LOGIN:
        raw = tokens.get_or_issue(session, s, "app_login", cfg["links"]["app_ttl_hours"])
        ctx = {"app_link": tokens.app_url(raw)}
        dispatch(session, s, "parent", "app_link", f"applink:{s.id}", ctx, step="app_link", stage_guard=s.stage)
        if s.student_phone:
            dispatch(session, s, "student", "app_link_student", f"applink:{s.id}", ctx, step="app_link",
                     stage_guard=s.stage)
        _schedule_reminder(session, s, 1, window_next(cfg, clock.now()))
    elif s.stage == Stage.IN_APP_ONBOARDING:
        if s.tree_version is None:
            s.tree_version = current_tree(session).version
    elif s.stage == Stage.ACTIVE:
        dispatch(session, s, "cro", "cro_onboarded", f"onboarded:{s.id}", {}, step="cro_onboarded")
        engagement.schedule_next_check(session, s)


# ---------------------------------------------------------------- Stage 3/4 reminders

def _schedule_reminder(session: Session, s: Student, n: int, base: datetime) -> None:
    cfg = settings_store.get_all(session)
    run_at = window_next(cfg, base + timedelta(hours=float(cfg["reminders"]["interval_hours"])))
    jobs.enqueue(session, "reminder", run_at, student_id=s.id,
                 payload={"stage": s.stage, "n": n, "cycle": s.reminder_cycle},
                 dedupe_key=f"reminder:{s.id}:{s.stage}:c{s.reminder_cycle}:n{n}")


@jobs.handler("reminder")
def handle_reminder(session: Session, job) -> None:
    s = lock_student(session, job.student_id)
    p = job.payload
    if s.stage != p["stage"] or s.paused or s.reminder_cycle != p["cycle"] or s.stage_reminders_sent >= p["n"]:
        return None  # superseded / paused / already done -> no-op
    cfg = settings_store.get_all(session)
    r = cfg["reminders"]
    n = p["n"]
    key = f"reminder:{s.id}:{s.stage}:c{s.reminder_cycle}:n{n}"
    ctx = {"reminder_no": n}
    if s.stage == Stage.AWAITING_PARENT_FORM:
        ctx["form_link"] = tokens.form_url(tokens.get_or_issue(session, s, "parent_form", cfg["links"]["form_ttl_hours"]))
        dispatch(session, s, "parent", "parent_form_reminder", key, ctx, step=f"form_reminder_{n}", stage_guard=s.stage)
        dispatch(session, s, "cro", "cro_form_reminder", key, ctx, step=f"form_reminder_{n}", stage_guard=s.stage)
    else:
        ctx["app_link"] = tokens.app_url(tokens.get_or_issue(session, s, "app_login", cfg["links"]["app_ttl_hours"]))
        dispatch(session, s, "parent", "app_link_reminder", key, ctx, step=f"app_reminder_{n}", stage_guard=s.stage)
        if s.student_phone:
            dispatch(session, s, "student", "app_link_reminder_student", key, ctx, step=f"app_reminder_{n}",
                     stage_guard=s.stage)
        dispatch(session, s, "cro", "cro_app_reminder", key, ctx, step=f"app_reminder_{n}", stage_guard=s.stage)
    s.stage_reminders_sent = n
    timeline(session, s.id, "reminder", f"Reminder #{n} for {s.stage} queued")

    if n == int(r["escalate_after"]):
        s.escalation_level = max(s.escalation_level, 1)
        dispatch(session, s, "cro", "cro_escalation", f"escalate:{s.id}:{s.stage}:c{s.reminder_cycle}", ctx,
                 step="escalation_call", stage_guard=s.stage)
        timeline(session, s.id, "escalation", f"Escalated to CRO {s.cro.name} for a call after {n} reminders")
    if n >= int(r["max_reminders"]):
        s.escalation_level = 2
        dispatch(session, s, "cro", "cro_stalled", f"stalled:{s.id}:{s.stage}:c{s.reminder_cycle}", ctx,
                 step="stalled", stage_guard=s.stage)
        timeline(session, s.id, "stalled", f"Automated reminders stopped after {n}; needs manual follow-up")
        return None
    _schedule_reminder(session, s, n + 1, clock.now())
    return None


# ---------------------------------------------------------------- admin overrides

def pause(session: Session, s: Student) -> None:
    if s.paused:
        return
    s.paused = True
    jobs.cancel_pending(session, s.id, ["reminder"])
    timeline(session, s.id, "paused", "Automation paused by admin")


def resume(session: Session, s: Student) -> None:
    """Resume (or restart after 'stalled'): fresh reminder cycle."""
    from app import engagement
    s.paused = False
    s.reminder_cycle += 1
    s.stage_reminders_sent, s.escalation_level = 0, 0
    if s.stage in Stage.REMINDER_STAGES:
        _schedule_reminder(session, s, 1, clock.now())
    if s.stage == Stage.ACTIVE:
        engagement.schedule_next_check(session, s)
    timeline(session, s.id, "resumed", "Automation resumed by admin (reminder counter reset)")


def resend(session: Session, s: Student, request_id: str, ignore_quiet_hours: bool, rotate_link: bool) -> int:
    """Manual override. request_id (generated by the UI per click-intent) makes
    double-clicks harmless."""
    cfg = settings_store.get_all(session)
    key = f"override:{s.id}:{request_id}"
    kw = dict(is_override=True, ignore_quiet_hours=ignore_quiet_hours)
    if s.stage == Stage.AWAITING_PARENT_FORM:
        ttl = cfg["links"]["form_ttl_hours"]
        raw = tokens.issue(session, s, "parent_form", ttl, revoke_old=True) if rotate_link \
            else tokens.get_or_issue(session, s, "parent_form", ttl)
        out = dispatch(session, s, "parent", "parent_form_link", key, {"form_link": tokens.form_url(raw)},
                       step="parent_form_link (manual)", **kw)
    elif s.stage == Stage.AWAITING_APP_LOGIN:
        ttl = cfg["links"]["app_ttl_hours"]
        raw = tokens.issue(session, s, "app_login", ttl, revoke_old=True) if rotate_link \
            else tokens.get_or_issue(session, s, "app_login", ttl)
        ctx = {"app_link": tokens.app_url(raw)}
        out = dispatch(session, s, "parent", "app_link", key, ctx, step="app_link (manual)", **kw)
        if s.student_phone:
            out += dispatch(session, s, "student", "app_link_student", key, ctx, step="app_link (manual)", **kw)
    else:
        raise PipelineError(f"nothing to resend in stage {s.stage}")
    timeline(session, s.id, "manual_resend", f"Admin resent current step{' (link rotated)' if rotate_link else ''}")
    return len(out)


# ---------------------------------------------------------------- Stage 4: parent form

FORM_FIELDS = ["parent_name", "relationship", "student_dob", "grade", "school", "city", "student_phone",
               "language", "consent"]


def submit_form(session: Session, raw: str, data: dict) -> Student:
    tok, err = tokens.resolve(session, raw, "parent_form")
    if err == "used":
        raise PipelineError("This form has already been submitted. Thank you!", 409)
    if err:
        raise PipelineError("This link is invalid or has expired. Please contact your Alcovia CRO.", 410)
    s = lock_student(session, tok.student_id)
    if not data.get("consent"):
        raise PipelineError("Please accept the consent checkbox", 422)
    for f in ("grade", "school", "city"):
        if not str(data.get(f) or "").strip():
            raise PipelineError(f"{f} is required", 422)
    phone = normalize_phone(data.get("student_phone"))
    clean = {k: data.get(k) for k in FORM_FIELDS}
    clean["student_phone"] = phone
    tok.used_at = clock.now()
    s.form_data = clean
    if phone:
        s.student_phone = phone
    if clean.get("parent_name"):
        s.parent_name = str(clean["parent_name"]).strip()[:120] or s.parent_name
    timeline(session, s.id, "form_submitted", "Parent submitted onboarding form")
    apply_fact(session, s, "form_submitted_at")
    return s


def form_view(session: Session, raw: str) -> dict:
    tok, err = tokens.resolve(session, raw, "parent_form")
    if err:
        if tok is not None:
            timeline(session, tok.student_id, "link_problem", f"Parent opened a form link that is {err}")
        return {"ok": False, "error": err}
    s = session.get(Student, tok.student_id)
    # Expose only what the parent needs to see - nothing about other students.
    return {"ok": True, "student_first_name": s.name.split()[0], "parent_name": s.parent_name,
            "student_phone": s.student_phone, "expires_at": tok.expires_at.isoformat()}


# ---------------------------------------------------------------- Stage 4/5: app

def resolve_app_student(session: Session, raw: str) -> Student:
    tok, err = tokens.resolve(session, raw, "app_login")
    if err:
        raise PipelineError("invalid or expired app link", 401)
    return lock_student(session, tok.student_id)


def mark_install_link_opened(session: Session, raw: str) -> Student:
    s = resolve_app_student(session, raw)
    if s.app_link_opened_at is None:
        s.app_link_opened_at = clock.now()
        timeline(session, s.id, "app_link_opened", "Install link opened (APK download started)")
    return s


def app_login(session: Session, raw: str) -> Student:
    s = resolve_app_student(session, raw)
    if s.first_login_at is None:
        timeline(session, s.id, "first_login", "Student logged into the app for the first time")
    s.last_activity_at = clock.now()
    apply_fact(session, s, "first_login_at")
    return s


def current_tree(session: Session) -> QuestionTreeVersion:
    return session.scalars(select(QuestionTreeVersion).order_by(QuestionTreeVersion.version.desc())).first()


def save_tree(session: Session, tree: dict, note: str | None) -> QuestionTreeVersion:
    errs = decision.validate(tree)
    if errs:
        raise PipelineError("; ".join(errs), 422)
    v = (current_tree(session).version if current_tree(session) else 0) + 1
    row = QuestionTreeVersion(version=v, tree=tree, note=note, created_at=clock.now())
    session.add(row)
    return row


def tree_for(session: Session, s: Student) -> dict:
    """Students are pinned to the tree version they started with, so an admin
    edit never reshuffles someone mid-flow. New students get the new tree."""
    if s.tree_version is None:
        s.tree_version = current_tree(session).version
    return session.get(QuestionTreeVersion, s.tree_version).tree


def answers_of(session: Session, s: Student) -> dict:
    return {a.question_id: a.value for a in session.scalars(select(Answer).where(Answer.student_id == s.id))}


def onboarding_state(session: Session, s: Student) -> dict:
    return decision.next_step(tree_for(session, s), answers_of(session, s))


def answer_question(session: Session, s: Student, qid: str, value) -> dict:
    if s.stage != Stage.IN_APP_ONBOARDING:
        raise PipelineError("onboarding is not in progress", 409)
    tree = tree_for(session, s)
    answers = answers_of(session, s)
    state = decision.next_step(tree, answers)
    visible = {q["id"]: q for q in decision.visible_questions(tree, decision.prune(tree, answers))}
    current = state["question"]
    # Accept the question we are offering, or an edit of an earlier visible answer.
    if not ((current and current["id"] == qid) or (qid in answers and qid in visible)):
        raise PipelineError("that question is not available", 409)
    q = visible[qid]
    err = decision.validate_answer(q, value)
    if err:
        raise PipelineError(err, 422)
    row = session.scalars(select(Answer).where(Answer.student_id == s.id, Answer.question_id == qid)).first()
    if row:
        row.value, row.answered_at = value, clock.now()
    else:
        session.add(Answer(student_id=s.id, question_id=qid, value=value, answered_at=clock.now()))
    answers[qid] = value
    kept = decision.prune(tree, answers)
    for dropped in set(answers) - set(kept):  # branch changed -> drop stale answers
        session.query(Answer).filter(Answer.student_id == s.id, Answer.question_id == dropped).delete()
    session.flush()
    s.last_activity_at = clock.now()
    state = decision.next_step(tree, kept)
    if state["done"]:
        timeline(session, s.id, "onboarding_completed", "Student completed in-app onboarding")
        apply_fact(session, s, "onboarding_completed_at")
    return state


# ---------------------------------------------------------------- seed

def seed(session: Session) -> None:
    if session.scalar(select(func.count(Cro.id))) == 0:
        session.add_all([
            Cro(name="Ananya Rao", phone="+919800000101", email="ananya.cro@alcovia.test"),
            Cro(name="Vikram Mehta", phone="+919800000102", email="vikram.cro@alcovia.test"),
        ])
    if current_tree(session) is None:
        session.add(QuestionTreeVersion(version=1, tree=decision.DEFAULT_TREE, note="default",
                                        created_at=clock.now()))


def active_link(session: Session, s: Student, purpose: str) -> str | None:
    """Admin-only helper to show the live link (for support & demo)."""
    tok = session.scalars(select(AccessToken).where(
        AccessToken.student_id == s.id, AccessToken.purpose == purpose, AccessToken.revoked_at.is_(None),
        AccessToken.used_at.is_(None), AccessToken.expires_at > clock.now()).order_by(AccessToken.id.desc())).first()
    if not tok:
        return None
    raw = tokens._derive(tok.nonce)
    return tokens.form_url(raw) if purpose == "parent_form" else tokens.app_url(raw)
