"""Admin API: pipeline, history, overrides, config, attention, metrics, simulator."""
import json
import statistics
import uuid
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import func, select

from app import clock, config, decision, engagement, jobs, pipeline, settings_store
from app.db import session_scope
from app.models import (Answer, Cro, Job, MentorSession, Notification, ProviderMessage, Stage, Student,
                        StudyLog, TimelineEvent, TriggerEvent)
from app.pipeline import PipelineError
from app.quiet_hours import at_local_time, local_date, next_allowed
from app.routes.webhooks import process_razorpay, sign


def require_admin(x_admin_token: str | None = Header(None)):
    if x_admin_token != config.ADMIN_TOKEN:
        raise HTTPException(401, "admin token required")


router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_admin)])


def _iso(dt):
    return dt.isoformat() if dt else None


def _wrap(fn):
    try:
        return fn()
    except PipelineError as e:
        raise HTTPException(e.status, str(e))


def _student_row(s: Student, last_n: Notification | None) -> dict:
    return {
        "id": s.id, "name": s.name, "parent_name": s.parent_name, "parent_phone": s.parent_phone,
        "parent_email": s.parent_email, "student_phone": s.student_phone, "cro": s.cro.name,
        "source": s.source, "stage": s.stage, "stage_entered_at": _iso(s.stage_entered_at),
        "hours_in_stage": round((clock.now() - s.stage_entered_at).total_seconds() / 3600, 1),
        "paused": s.paused, "escalation_level": s.escalation_level, "reminders_sent": s.stage_reminders_sent,
        "missed_log_streak": s.missed_log_streak, "enrolled_at": _iso(s.enrolled_at),
        "last_notification": {"status": last_n.status, "channel": last_n.channel, "step": last_n.step}
        if last_n else None,
    }


def _notif(n: Notification) -> dict:
    return {"id": n.id, "student_id": n.student_id, "role": n.recipient_role, "to": n.recipient_address,
            "channel": n.channel, "step": n.step, "template": n.template_key, "subject": n.subject, "body": n.body,
            "status": n.status, "attempts": n.attempts, "error": n.last_error, "error_kind": n.error_kind,
            "is_override": n.is_override, "fallback_of": n.parent_notification_id,
            "scheduled_for": _iso(n.scheduled_for), "sent_at": _iso(n.sent_at),
            "delivered_at": _iso(n.delivered_at), "failed_at": _iso(n.failed_at), "created_at": _iso(n.created_at),
            "acknowledged": n.acknowledged}


# ------------------------------------------------------------------ pipeline

@router.get("/students")
def list_students(stage: str | None = None, q: str | None = None):
    with session_scope() as s:
        stmt = select(Student).order_by(Student.id.desc())
        if stage:
            stmt = stmt.where(Student.stage == stage)
        if q:
            like = f"%{q.lower()}%"
            stmt = stmt.where(func.lower(Student.name).like(like) | func.lower(Student.parent_name).like(like)
                              | Student.parent_phone.like(like))
        students = s.scalars(stmt).all()
        last = {}
        if students:
            sub = select(func.max(Notification.id)).where(Notification.student_id.in_([x.id for x in students])) \
                .group_by(Notification.student_id)
            for n in s.scalars(select(Notification).where(Notification.id.in_(sub))):
                last[n.student_id] = n
        counts = dict(s.execute(select(Student.stage, func.count()).group_by(Student.stage)).all())
        return {"students": [_student_row(x, last.get(x.id)) for x in students],
                "stage_counts": {st: counts.get(st, 0) for st in Stage.ORDER}}


@router.get("/students/{sid}")
def student_detail(sid: int):
    with session_scope() as s:
        st = s.get(Student, sid)
        if not st:
            raise HTTPException(404)
        notifs = s.scalars(select(Notification).where(Notification.student_id == sid).order_by(Notification.id)).all()
        tl = s.scalars(select(TimelineEvent).where(TimelineEvent.student_id == sid).order_by(TimelineEvent.id)).all()
        pending = s.scalars(select(Job).where(Job.student_id == sid, Job.status.in_(["pending", "running", "failed"]))
                            .order_by(Job.run_at)).all()
        answers = s.scalars(select(Answer).where(Answer.student_id == sid).order_by(Answer.answered_at)).all()
        sessions = s.scalars(select(MentorSession).where(MentorSession.student_id == sid)
                             .order_by(MentorSession.scheduled_at)).all()
        logs = s.scalars(select(StudyLog).where(StudyLog.student_id == sid).order_by(StudyLog.log_date.desc())).all()
        return {
            "student": _student_row(st, notifs[-1] if notifs else None),
            "facts": {"enrolled_at": _iso(st.enrolled_at), "form_submitted_at": _iso(st.form_submitted_at),
                      "app_link_opened_at": _iso(st.app_link_opened_at), "first_login_at": _iso(st.first_login_at),
                      "onboarding_completed_at": _iso(st.onboarding_completed_at),
                      "last_activity_at": _iso(st.last_activity_at)},
            "form_data": st.form_data,
            "links": {"parent_form": pipeline.active_link(s, st, "parent_form"),
                      "app": pipeline.active_link(s, st, "app_login")},
            "timeline": [{"kind": e.kind, "message": e.message, "at": _iso(e.at)} for e in tl],
            "notifications": [_notif(n) for n in notifs],
            "scheduled_jobs": [{"id": j.id, "kind": j.kind, "run_at": _iso(j.run_at), "status": j.status,
                                "payload": j.payload, "error": j.last_error} for j in pending],
            "answers": [{"question_id": a.question_id, "value": a.value, "at": _iso(a.answered_at)} for a in answers],
            "tree_version": st.tree_version,
            "sessions": [{"id": m.id, "kind": m.kind, "title": m.title, "scheduled_at": _iso(m.scheduled_at),
                          "status": m.status} for m in sessions],
            "study_logs": [l.log_date for l in logs],
        }


@router.post("/trials")
def grant_trial(body: dict):
    """body.request_id is generated once per form-open by the UI, so a
    double-click or a retry never creates two onboardings."""
    request_id = body.get("request_id") or str(uuid.uuid4())

    def run():
        pipeline.clean_enrollment_data(body)  # reject bad input with 422 up front
        with session_scope() as s:
            st, outcome = pipeline.enroll(s, source="trial", external_id=request_id, event_type="admin.trial",
                                          data=body, payload={"granted_by": "admin", **body})
            return {"outcome": outcome, "student_id": st.id if st else None}
    return _wrap(run)


@router.post("/students/{sid}/pause")
def pause(sid: int):
    with session_scope() as s:
        pipeline.pause(s, pipeline.lock_student(s, sid))
    return {"ok": True}


@router.post("/students/{sid}/resume")
def resume(sid: int):
    with session_scope() as s:
        pipeline.resume(s, pipeline.lock_student(s, sid))
    return {"ok": True}


@router.post("/students/{sid}/resend")
def resend(sid: int, body: dict):
    def run():
        with session_scope() as s:
            n = pipeline.resend(s, pipeline.lock_student(s, sid), body.get("request_id") or str(uuid.uuid4()),
                                bool(body.get("ignore_quiet_hours")), bool(body.get("rotate_link")))
            return {"ok": True, "queued": n}
    return _wrap(run)


@router.post("/students/{sid}/sessions")
def add_session(sid: int, body: dict):
    with session_scope() as s:
        st = pipeline.lock_student(s, sid)
        if body.get("in_minutes") is not None:
            at = clock.now() + timedelta(minutes=float(body["in_minutes"]))
        else:
            at = datetime.fromisoformat(body["scheduled_at"])
            if at.tzinfo is None:
                raise HTTPException(422, "scheduled_at must include a timezone")
        ms = engagement.create_session(s, st, body.get("kind", "mentor"), body.get("title", "Mentor 1:1"), at)
        return {"ok": True, "session_id": ms.id}


# ------------------------------------------------------------------ outbox & attention

@router.get("/notifications")
def notifications(status: str | None = None, limit: int = 200):
    with session_scope() as s:
        stmt = select(Notification).order_by(Notification.id.desc()).limit(min(limit, 1000))
        if status:
            stmt = stmt.where(Notification.status == status)
        rows = s.scalars(stmt).all()
        names = dict(s.execute(select(Student.id, Student.name)).all())
        return [{**_notif(n), "student_name": names.get(n.student_id)} for n in rows]


@router.get("/provider-outbox")
def provider_outbox(limit: int = 200):
    """Exactly what the mock providers 'sent' to phones/inboxes."""
    with session_scope() as s:
        rows = s.scalars(select(ProviderMessage).order_by(ProviderMessage.id.desc()).limit(limit)).all()
        return [{"id": r.id, "channel": r.channel, "to": r.to, "subject": r.subject, "body": r.body,
                 "provider_ref": r.provider_ref, "at": _iso(r.created_at)} for r in rows]


@router.get("/attention")
def attention():
    with session_scope() as s:
        cfg = settings_store.get_all(s)
        names = dict(s.execute(select(Student.id, Student.name)).all())
        failed = s.scalars(select(Notification).where(Notification.status == "failed",
                                                      Notification.acknowledged.is_(False))
                           .order_by(Notification.id.desc())).all()
        # A failure that a later fallback recovered (e.g. not on WhatsApp ->
        # SMS delivered) is handled; don't make ops look at it.
        parents = dict(s.execute(select(Notification.id, Notification.parent_notification_id)
                                 .where(Notification.parent_notification_id.is_not(None))).all())
        recovered = set()
        for (nid,) in s.execute(select(Notification.id).where(Notification.status.in_(["sent", "delivered"]),
                                                              Notification.parent_notification_id.is_not(None))):
            while nid in parents:
                nid = parents[nid]
                recovered.add(nid)
        failed = [n for n in failed if n.id not in recovered]
        stuck_cut = clock.now() - timedelta(hours=float(cfg["reminders"]["stuck_after_hours"]))
        stuck = s.scalars(select(Student).where(
            Student.stage != Stage.ACTIVE,
            (Student.stage_entered_at < stuck_cut) | (Student.escalation_level > 0) | Student.paused)
            .order_by(Student.stage_entered_at)).all()
        inactive = s.scalars(select(Student).where(Student.stage == Stage.ACTIVE, Student.escalation_level > 0)).all()
        bad_triggers = s.scalars(select(TriggerEvent).where(TriggerEvent.status == "invalid",
                                                            TriggerEvent.acknowledged.is_(False))).all()
        failed_jobs = s.scalars(select(Job).where(Job.status == "failed")).all()

        def cat(n):
            return {"invalid_number": "Invalid number", "not_on_whatsapp": "Not on WhatsApp",
                    "bounced": "Bounced email", "invalid_email": "Invalid email",
                    "retries_exhausted": "Provider failing"}.get(n.error_kind, n.error_kind or "Failed")

        def reason(st):
            if st.paused:
                return "Automation paused"
            if st.escalation_level >= 2:
                return f"Stalled: reminders stopped after {st.stage_reminders_sent}"
            if st.escalation_level == 1:
                return f"Escalated: CRO call needed ({st.stage_reminders_sent} reminders unanswered)"
            return f"Stuck {round((clock.now() - st.stage_entered_at).total_seconds() / 3600)}h in stage"

        return {
            "failed_sends": [{**_notif(n), "category": cat(n), "student_name": names.get(n.student_id)} for n in failed],
            "stuck_students": [{**_student_row(x, None), "reason": reason(x)} for x in stuck],
            "inactive_students": [{**_student_row(x, None), "reason": f"Missed {x.missed_log_streak} study logs"}
                                  for x in inactive],
            "invalid_triggers": [{"id": t.id, "source": t.source, "external_id": t.external_id, "error": t.error,
                                  "received_at": _iso(t.received_at)} for t in bad_triggers],
            "failed_jobs": [{"id": j.id, "kind": j.kind, "student_id": j.student_id, "error": j.last_error}
                            for j in failed_jobs],
        }


@router.post("/attention/notifications/{nid}/ack")
def ack_notification(nid: int):
    with session_scope() as s:
        s.get(Notification, nid).acknowledged = True
    return {"ok": True}


@router.post("/attention/triggers/{tid}/ack")
def ack_trigger(tid: int):
    with session_scope() as s:
        s.get(TriggerEvent, tid).acknowledged = True
    return {"ok": True}


@router.post("/students/{sid}/contact")
def update_contact(sid: int, body: dict):
    """Fix a bad number/email from Needs Attention, then resend."""
    def run():
        with session_scope() as s:
            st = pipeline.lock_student(s, sid)
            if body.get("parent_phone"):
                st.parent_phone = pipeline.normalize_phone(body["parent_phone"])
            if body.get("parent_email"):
                st.parent_email = body["parent_email"].strip().lower()
            if "student_phone" in body:
                st.student_phone = pipeline.normalize_phone(body["student_phone"])
            from app.notify import timeline
            timeline(s, st.id, "contact_updated", "Contact details updated by admin")
            return {"ok": True}
    return _wrap(run)


# ------------------------------------------------------------------ config

@router.get("/config")
def get_config():
    with session_scope() as s:
        cfg = settings_store.get_all(s)
        cros = s.scalars(select(Cro)).all()
        return {"config": cfg, "cros": [{"id": c.id, "name": c.name, "phone": c.phone, "email": c.email} for c in cros]}


@router.put("/config")
def put_config(body: dict):
    with session_scope() as s:
        merged = settings_store._deep_merge(settings_store.get_all(s), body)
        errs = settings_store.validate(merged)
        if errs:
            raise HTTPException(422, "; ".join(errs))
        for k, v in body.items():
            if k in settings_store.EDITABLE_KEYS:
                settings_store.put(s, k, merged[k])
    return {"ok": True}


@router.get("/question-tree")
def get_tree():
    with session_scope() as s:
        cur = pipeline.current_tree(s)
        return {"version": cur.version, "tree": cur.tree, "note": cur.note, "created_at": _iso(cur.created_at)}


@router.put("/question-tree")
def put_tree(body: dict):
    def run():
        with session_scope() as s:
            row = pipeline.save_tree(s, body["tree"], body.get("note"))
            return {"ok": True, "version": row.version}
    return _wrap(run)


@router.post("/question-tree/preview")
def preview_tree(body: dict):
    tree = body["tree"]
    errs = decision.validate(tree)
    if errs:
        raise HTTPException(422, "; ".join(errs))
    return decision.next_step(tree, body.get("answers") or {})


# ------------------------------------------------------------------ metrics

@router.get("/metrics")
def metrics():
    with session_scope() as s:
        students = s.scalars(select(Student)).all()

        def med_hours(pairs):
            vals = [(b - a).total_seconds() / 3600 for a, b in pairs if a and b]
            return round(statistics.median(vals), 1) if vals else None

        by_status = dict(s.execute(select(Notification.status, func.count()).group_by(Notification.status)).all())
        by_channel = {}
        for ch, st_, c in s.execute(select(Notification.channel, Notification.status, func.count())
                                    .group_by(Notification.channel, Notification.status)):
            by_channel.setdefault(ch, {})[st_] = c
        total = len(students) or 1
        return {
            "funnel": {
                "enrolled": len(students),
                "form_submitted": sum(1 for x in students if x.form_submitted_at),
                "first_login": sum(1 for x in students if x.first_login_at),
                "onboarded": sum(1 for x in students if x.onboarding_completed_at),
            },
            "median_hours": {
                "paid_to_form": med_hours([(x.enrolled_at, x.form_submitted_at) for x in students]),
                "form_to_login": med_hours([(x.form_submitted_at, x.first_login_at) for x in students]),
                "paid_to_onboarded": med_hours([(x.enrolled_at, x.onboarding_completed_at) for x in students]),
            },
            "zero_touch_rate": round(sum(1 for x in students if x.onboarding_completed_at
                                         and x.escalation_level == 0) / total, 2),
            "escalated_now": sum(1 for x in students if x.escalation_level > 0),
            "notifications_by_status": by_status,
            "notifications_by_channel": by_channel,
        }


# ------------------------------------------------------------------ simulator / clock

@router.get("/clock")
def get_clock():
    with session_scope() as s:
        cfg = settings_store.get_all(s)
    now = clock.now()
    qh = cfg["quiet_hours"]
    nxt = jobs.next_due_at()
    return {"now": now.isoformat(), "offset_hours": round(clock.offset_seconds() / 3600, 2),
            "timezone": cfg["timezone"],
            "in_send_window": next_allowed(now, qh["window_start"], qh["window_end"], cfg["timezone"]) == now,
            "next_job_at": _iso(nxt)}


@router.post("/clock/advance")
def advance(body: dict):
    if body.get("to_next_window"):
        with session_scope() as s:
            cfg = settings_store.get_all(s)
        # Jump to the next window opening (e.g. next 08:00 IST).
        tz, start = cfg["timezone"], cfg["quiet_hours"]["window_start"]
        now = clock.now()
        target = at_local_time(local_date(now, tz), start, tz)
        if target <= now:
            target = at_local_time(local_date(now + timedelta(days=1), tz), start, tz)
        seconds = (target - now).total_seconds()
    elif body.get("to_next_job"):
        nxt = jobs.next_due_at()
        seconds = max(0.0, (nxt - clock.now()).total_seconds()) if nxt else 0.0
    else:
        seconds = float(body.get("hours", 0)) * 3600 + float(body.get("minutes", 0)) * 60
    if seconds < 0 or seconds > 30 * 86400:
        raise HTTPException(422, "can only move forward, up to 30 days")
    return jobs.advance(seconds)


@router.post("/sim/payment")
def simulate_payment(body: dict):
    """Builds a signed Razorpay payment.captured webhook and posts it through
    the real handler. `deliveries` > 1 replays the identical webhook."""
    pay_id = body.get("payment_id") or f"pay_{uuid.uuid4().hex[:14]}"
    evt = {"entity": "event", "event": "payment.captured", "contains": ["payment"],
           "payload": {"payment": {"entity": {
               "id": pay_id, "entity": "payment", "amount": int(body.get("amount", 2499900)), "currency": "INR",
               "status": "captured", "method": "upi", "email": body.get("parent_email"),
               "contact": body.get("parent_phone"),
               "notes": {k: body.get(k) for k in ("student_name", "student_phone", "parent_name", "parent_phone",
                                                  "parent_email")}}}},
           "created_at": int(clock.now().timestamp())}
    raw = json.dumps(evt).encode()
    results = []
    for _ in range(max(1, min(int(body.get("deliveries", 1)), 5))):
        results.append(process_razorpay(raw, sign(raw), f"evt_{pay_id}"))
    return {"payment_id": pay_id, "deliveries": results}
