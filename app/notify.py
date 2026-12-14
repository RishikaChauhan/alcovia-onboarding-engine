"""Outbox + delivery. Duplicate-proofing works in three layers:

1. Every logical message has a deterministic idempotency_key
   (e.g. reminder:42:AWAITING_PARENT_FORM:c0:n3:parent:0:whatsapp), UNIQUE in
   the notifications table -> the same reminder can't be queued twice.
2. The send job marks the row 'sending' and commits BEFORE calling the
   provider. If we crash after the provider accepted, the retry sees
   'sending' and asks the provider (by the same key) instead of resending.
3. The key is passed to the provider, which dedupes on it too.

Nothing fails silently: transient errors retry with backoff, permanent errors
fall back to the next channel in the lane, and an exhausted lane alerts the
CRO and shows in Needs Attention.
"""
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import clock, jobs, providers, settings_store
from app.models import Notification, Student, TimelineEvent
from app.quiet_hours import next_allowed


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def render(template: dict, ctx: dict) -> tuple[str, str]:
    return (template.get("subject", "").format_map(_SafeDict(ctx)),
            template.get("body", "").format_map(_SafeDict(ctx)))


def window_next(cfg: dict, at: datetime) -> datetime:
    qh = cfg["quiet_hours"]
    return next_allowed(at, qh["window_start"], qh["window_end"], cfg["timezone"])


def timeline(session: Session, student_id: int, kind: str, message: str, data: dict | None = None) -> None:
    session.add(TimelineEvent(student_id=student_id, kind=kind, message=message, data=data, at=clock.now()))


def base_ctx(student: Student) -> dict:
    hours = (clock.now() - student.stage_entered_at).total_seconds() / 3600
    return {
        "student_name": student.name,
        "student_first_name": student.name.split()[0],
        "parent_name": student.parent_name,
        "parent_phone": student.parent_phone,
        "parent_email": student.parent_email,
        "cro_name": student.cro.name,
        "cro_phone": student.cro.phone,
        "source": student.source,
        "stage": student.stage,
        "hours_in_stage": f"{hours:.0f}",
    }


def _addresses(student: Student, role: str) -> dict:
    if role == "parent":
        return {"whatsapp": student.parent_phone, "sms": student.parent_phone, "email": student.parent_email}
    if role == "student":
        return {"whatsapp": student.student_phone, "sms": student.student_phone, "email": None}
    if role == "cro":
        return {"whatsapp": student.cro.phone, "sms": student.cro.phone, "email": student.cro.email}
    raise ValueError(role)


def dispatch(session: Session, student: Student, role: str, template_key: str, key_base: str, ctx: dict, *,
             step: str, stage_guard: str | None = None, is_override: bool = False,
             ignore_quiet_hours: bool = False, expires_at: datetime | None = None) -> list[Notification]:
    """Queue one logical message to one role across all its delivery lanes."""
    cfg = settings_store.get_all(session)
    tmpl = cfg["templates"][template_key]
    subject, body = render(tmpl, {**base_ctx(student), **ctx})
    addrs = _addresses(student, role)
    out = []
    for i, lane in enumerate(cfg["delivery"][role]):
        chain = [ch for ch in lane if addrs.get(ch)]
        if not chain:
            continue  # e.g. student gave no phone number
        n = _create(session, student=student, role=role, address=addrs[chain[0]], channel=chain[0],
                    fallback=chain[1:], template_key=template_key, step=step, subject=subject, body=body,
                    key=f"{key_base}:{role}:{i}:{chain[0]}", stage_guard=stage_guard, is_override=is_override,
                    ignore_quiet_hours=ignore_quiet_hours, expires_at=expires_at, cfg=cfg)
        out.append(n)
    return out


def _create(session: Session, *, student: Student, role: str, address: str, channel: str, fallback: list,
            template_key: str, step: str, subject: str, body: str, key: str, stage_guard: str | None,
            is_override: bool, ignore_quiet_hours: bool, expires_at: datetime | None, cfg: dict,
            parent_id: int | None = None) -> Notification:
    existing = session.scalars(select(Notification).where(Notification.idempotency_key == key)).first()
    if existing:
        return existing
    now = clock.now()
    when = now if ignore_quiet_hours else window_next(cfg, now)
    n = Notification(student_id=student.id, recipient_role=role, recipient_address=address, channel=channel,
                     template_key=template_key, step=step, subject=subject, body=body, idempotency_key=key,
                     status="queued", fallback_chain=fallback, parent_notification_id=parent_id,
                     stage_guard=stage_guard, is_override=is_override, ignore_quiet_hours=ignore_quiet_hours,
                     scheduled_for=when, expires_at=expires_at, created_at=now)
    try:
        with session.begin_nested():
            session.add(n)
    except IntegrityError:
        return session.scalars(select(Notification).where(Notification.idempotency_key == key)).one()
    jobs.enqueue(session, "send_notification", when, student_id=student.id,
                 payload={"notification_id": n.id}, dedupe_key=f"send:{n.id}", max_attempts=10)
    return n


def _cancel(session: Session, n: Notification, reason: str) -> None:
    n.status, n.last_error = "cancelled", reason
    timeline(session, n.student_id, "notification_cancelled", f"{n.step} to {n.recipient_role} via {n.channel} cancelled: {reason}")


def _mark_sent(session: Session, n: Notification, provider_ref: str, status: str) -> None:
    now = clock.now()
    n.provider_ref, n.status, n.sent_at = provider_ref, status, now
    if status == "delivered":
        n.delivered_at = now


def _fail(session: Session, n: Notification, kind: str, error: str) -> None:
    cfg = settings_store.get_all(session)
    n.status, n.error_kind, n.last_error, n.failed_at = "failed", kind, error, clock.now()
    student = session.get(Student, n.student_id)
    timeline(session, n.student_id, "notification_failed",
             f"{n.step} to {n.recipient_role} via {n.channel} failed ({kind}): {error}")
    if n.fallback_chain:
        nxt, rest = n.fallback_chain[0], n.fallback_chain[1:]
        addr = _addresses(student, n.recipient_role)[nxt]
        _create(session, student=student, role=n.recipient_role, address=addr, channel=nxt, fallback=rest,
                template_key=n.template_key, step=n.step, subject=n.subject, body=n.body,
                key=f"{n.idempotency_key}>fb:{nxt}", stage_guard=n.stage_guard, is_override=n.is_override,
                ignore_quiet_hours=n.ignore_quiet_hours, expires_at=n.expires_at, cfg=cfg, parent_id=n.id)
        timeline(session, n.student_id, "fallback", f"Falling back to {nxt} for {n.step} ({n.recipient_role})")
    elif n.recipient_role != "cro":
        # Lane exhausted: a human needs to know.
        dispatch(session, student, "cro", "cro_delivery_failed", f"deliveryfail:{n.id}",
                 {"recipient_role": n.recipient_role, "failed_step": n.step,
                  "failed_address": n.recipient_address, "failed_error": error},
                 step="delivery_failed_alert")


@jobs.handler("send_notification")
def handle_send(session: Session, job) -> datetime | None:
    n = session.get(Notification, job.payload["notification_id"])
    if n.status in ("sent", "delivered", "failed", "cancelled"):
        return None  # already handled -> idempotent no-op
    student = session.get(Student, n.student_id)
    cfg = settings_store.get_all(session)
    now = clock.now()

    if not n.is_override:
        if student.paused:
            _cancel(session, n, "automation paused for this student")
            return None
        if n.stage_guard and student.stage != n.stage_guard:
            _cancel(session, n, f"superseded: student is now {student.stage}")
            return None
    if n.expires_at and now > n.expires_at:
        _cancel(session, n, "no longer relevant (expired before it could be sent)")
        return None
    if not n.ignore_quiet_hours:
        allowed = window_next(cfg, now)
        if allowed > now:
            n.scheduled_for = allowed
            return allowed  # retry/backoff landed in quiet hours -> wait for 8 AM

    if n.status == "sending":
        # We crashed mid-send last time. Ask the provider before resending.
        prior = providers.lookup(n.idempotency_key)
        if prior:
            _mark_sent(session, n, prior.provider_ref, "delivered")
            timeline(session, n.student_id, "send_reconciled", f"Recovered {n.step} via {n.channel} after restart (not resent)")
            return None

    n.status = "sending"
    n.attempts += 1
    session.commit()

    retry_cfg = cfg["retries"]
    try:
        res = providers.send(n.channel, n.recipient_address, n.subject, n.body, n.idempotency_key, cfg["simulation"])
    except providers.TransientError as e:
        n.last_error, n.error_kind = str(e), "transient"
        if n.attempts < int(retry_cfg["max_attempts"]):
            backoffs = retry_cfg["backoff_minutes"]
            wait = backoffs[min(n.attempts - 1, len(backoffs) - 1)]
            n.status = "queued"
            n.scheduled_for = clock.now() + timedelta(minutes=wait)
            timeline(session, n.student_id, "send_retry",
                     f"{n.step} via {n.channel} failed ({e}); retry {n.attempts}/{retry_cfg['max_attempts']} in {wait} min")
            return n.scheduled_for
        _fail(session, n, "retries_exhausted", str(e))
        return None
    except providers.PermanentError as e:
        _fail(session, n, e.kind, str(e))
        return None

    _mark_sent(session, n, res["provider_ref"], res["status"])
    if res.get("async_bounce"):
        jobs.enqueue(session, "provider_callback", clock.now() + providers.BOUNCE_DELAY,
                     student_id=n.student_id, payload={"provider_ref": res["provider_ref"], "status": "bounced"},
                     dedupe_key=f"cb:{res['provider_ref']}")
    return None


def apply_provider_status(session: Session, provider_ref: str, status: str, error: str | None = None) -> bool:
    """Delivery-receipt webhook handler (real providers call this)."""
    n = session.scalars(select(Notification).where(Notification.provider_ref == provider_ref)).first()
    if n is None:
        return False
    if status == "delivered" and n.status == "sent":
        n.status, n.delivered_at = "delivered", clock.now()
    elif status in ("bounced", "failed", "undelivered") and n.status in ("sent", "delivered"):
        _fail(session, n, "bounced" if status == "bounced" else "undelivered",
              error or f"provider reported {status}")
    return True


@jobs.handler("provider_callback")
def handle_provider_callback(session: Session, job) -> None:
    apply_provider_status(session, job.payload["provider_ref"], job.payload["status"],
                          "Mailbox unavailable (hard bounce)")
    return None
