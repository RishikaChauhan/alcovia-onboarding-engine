from datetime import datetime

from sqlalchemy import (JSON, Boolean, ForeignKey, Index, Integer, String, Text,
                        UniqueConstraint)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime


class Stage:
    AWAITING_PARENT_FORM = "AWAITING_PARENT_FORM"
    AWAITING_APP_LOGIN = "AWAITING_APP_LOGIN"
    IN_APP_ONBOARDING = "IN_APP_ONBOARDING"
    ACTIVE = "ACTIVE"
    ORDER = [AWAITING_PARENT_FORM, AWAITING_APP_LOGIN, IN_APP_ONBOARDING, ACTIVE]
    # Stages where the parent/student owes us an action and reminders run.
    REMINDER_STAGES = [AWAITING_PARENT_FORM, AWAITING_APP_LOGIN]


class Cro(Base):
    __tablename__ = "cros"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    phone: Mapped[str] = mapped_column(String(20))
    email: Mapped[str] = mapped_column(String(200))
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class Student(Base):
    __tablename__ = "students"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    student_phone: Mapped[str | None] = mapped_column(String(20))
    parent_name: Mapped[str] = mapped_column(String(120))
    parent_phone: Mapped[str] = mapped_column(String(20))
    parent_email: Mapped[str] = mapped_column(String(200))
    # parent phone + normalised student name; stops a trial and a later payment
    # for the same kid from onboarding them twice.
    natural_key: Mapped[str] = mapped_column(String(200), index=True)
    cro_id: Mapped[int] = mapped_column(ForeignKey("cros.id"))
    source: Mapped[str] = mapped_column(String(20))  # payment | trial
    source_ref: Mapped[str] = mapped_column(String(120))

    # Stage is DERIVED from the fact timestamps below (pipeline.derive_stage);
    # it is never set directly, so it cannot drift from reality.
    stage: Mapped[str] = mapped_column(String(40), index=True)
    stage_entered_at: Mapped[datetime] = mapped_column(UTCDateTime)

    enrolled_at: Mapped[datetime] = mapped_column(UTCDateTime)
    form_submitted_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    app_link_opened_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    first_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    onboarding_completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_activity_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    escalation_level: Mapped[int] = mapped_column(Integer, default=0)  # 0 none, 1 CRO call, 2 stalled
    stage_reminders_sent: Mapped[int] = mapped_column(Integer, default=0)
    reminder_cycle: Mapped[int] = mapped_column(Integer, default=0)  # bumped on resume
    missed_log_streak: Mapped[int] = mapped_column(Integer, default=0)

    form_data: Mapped[dict | None] = mapped_column(JSON)
    tree_version: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)

    cro: Mapped[Cro] = relationship()


class TriggerEvent(Base):
    """Every inbound trigger (webhook or admin trial). The unique constraint on
    (source, external_id) is the idempotency gate for Stage 1."""
    __tablename__ = "trigger_events"
    __table_args__ = (UniqueConstraint("source", "external_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    source: Mapped[str] = mapped_column(String(20))
    external_id: Mapped[str] = mapped_column(String(120))
    event_type: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(20))  # accepted | linked_existing | invalid
    student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"))
    payload: Mapped[dict] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0)
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    received_at: Mapped[datetime] = mapped_column(UTCDateTime)


class TimelineEvent(Base):
    __tablename__ = "timeline_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column(JSON)
    at: Mapped[datetime] = mapped_column(UTCDateTime)


class Job(Base):
    """Durable scheduler. Everything time-based (reminders, sends, retries,
    nudges) is a row here, so a restart loses nothing."""
    __tablename__ = "jobs"
    __table_args__ = (Index("ix_jobs_due", "status", "run_at"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(40))
    student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"), index=True)
    run_at: Mapped[datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|running|done|failed|cancelled
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    dedupe_key: Mapped[str | None] = mapped_column(String(200), unique=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    locked_until: Mapped[datetime | None] = mapped_column(UTCDateTime)
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Notification(Base):
    """Our outbox: one row per (message, recipient, channel attempt chain link)."""
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int | None] = mapped_column(ForeignKey("students.id"), index=True)
    recipient_role: Mapped[str] = mapped_column(String(20))  # parent|student|cro
    recipient_address: Mapped[str] = mapped_column(String(200))
    channel: Mapped[str] = mapped_column(String(20))  # whatsapp|sms|email
    template_key: Mapped[str] = mapped_column(String(60))
    step: Mapped[str] = mapped_column(String(60))
    subject: Mapped[str | None] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    idempotency_key: Mapped[str] = mapped_column(String(300), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="queued")  # queued|sending|sent|delivered|failed|cancelled
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    error_kind: Mapped[str | None] = mapped_column(String(40))
    provider_ref: Mapped[str | None] = mapped_column(String(80), index=True)
    fallback_chain: Mapped[list] = mapped_column(JSON, default=list)
    parent_notification_id: Mapped[int | None] = mapped_column(ForeignKey("notifications.id"))
    stage_guard: Mapped[str | None] = mapped_column(String(40))
    is_override: Mapped[bool] = mapped_column(Boolean, default=False)
    ignore_quiet_hours: Mapped[bool] = mapped_column(Boolean, default=False)
    acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    scheduled_for: Mapped[datetime] = mapped_column(UTCDateTime)
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    delivered_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    failed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class ProviderMessage(Base):
    """What the (mock) SMS/WhatsApp/email provider actually received.
    Lives apart from our outbox on purpose: it plays the external system."""
    __tablename__ = "provider_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(300), unique=True)
    provider_ref: Mapped[str] = mapped_column(String(80))
    channel: Mapped[str] = mapped_column(String(20))
    to: Mapped[str] = mapped_column(String(200))
    subject: Mapped[str | None] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class AccessToken(Base):
    __tablename__ = "access_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(20))  # parent_form | app_login
    nonce: Mapped[str] = mapped_column(String(64))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Answer(Base):
    __tablename__ = "answers"
    __table_args__ = (UniqueConstraint("student_id", "question_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    question_id: Mapped[str] = mapped_column(String(60))
    value: Mapped[object] = mapped_column(JSON)
    answered_at: Mapped[datetime] = mapped_column(UTCDateTime)


class QuestionTreeVersion(Base):
    __tablename__ = "question_tree_versions"
    version: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    tree: Mapped[dict] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[object] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class StudyLog(Base):
    __tablename__ = "study_logs"
    __table_args__ = (UniqueConstraint("student_id", "log_date"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    log_date: Mapped[str] = mapped_column(String(10))  # IST calendar date
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)


class MentorSession(Base):
    __tablename__ = "mentor_sessions"
    id: Mapped[int] = mapped_column(primary_key=True)
    student_id: Mapped[int] = mapped_column(ForeignKey("students.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # mentor | class
    title: Mapped[str] = mapped_column(String(200))
    scheduled_at: Mapped[datetime] = mapped_column(UTCDateTime)
    status: Mapped[str] = mapped_column(String(20), default="scheduled")  # scheduled|attended|missed
    created_at: Mapped[datetime] = mapped_column(UTCDateTime)
