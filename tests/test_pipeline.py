from datetime import timedelta

from sqlalchemy import select

from app import clock, jobs
from app.db import session_scope
from app.models import Job, Notification, ProviderMessage, Stage, Student
from tests.conftest import IST, set_ist

PAY = {"student_name": "Aarav Sharma", "parent_name": "Neha Sharma", "parent_phone": "9876543210",
       "parent_email": "neha@example.com", "student_phone": "9876500001"}


def pay(client, **over):
    return client.post("/api/admin/sim/payment", json={**PAY, **over}).json()


def student():
    with session_scope() as s:
        return s.scalars(select(Student)).one()


def sent(role=None, step_prefix=None):
    with session_scope() as s:
        q = select(Notification).where(Notification.status.in_(["sent", "delivered"]))
        rows = s.scalars(q).all()
        return [n for n in rows if (role is None or n.recipient_role == role)
                and (step_prefix is None or n.step.startswith(step_prefix))]


def provider_count():
    with session_scope() as s:
        return len(s.scalars(select(ProviderMessage)).all())


def test_duplicate_webhooks_onboard_once(client):
    set_ist("2026-12-15 10:00")
    r = client.post("/api/admin/sim/payment", json={**PAY, "deliveries": 3}).json()
    outcomes = [d["outcome"] for d in r["deliveries"]]
    assert outcomes == ["created", "duplicate", "duplicate"]
    jobs.run_due_jobs()
    # parent: whatsapp + email, cro: email  -> exactly 3 messages, not 9
    assert len(sent(step_prefix="parent_form_link")) == 2
    assert len(sent(step_prefix="cro_new_student")) == 1


def test_trial_double_click_and_trial_then_payment(client):
    set_ist("2026-12-15 10:00")
    body = {**PAY, "request_id": "req-1"}
    a = client.post("/api/admin/trials", json=body).json()
    b = client.post("/api/admin/trials", json=body).json()
    assert a["outcome"] == "created" and b["outcome"] == "duplicate"
    # Same kid pays later -> linked, onboarding NOT restarted
    c = pay(client)
    assert c["deliveries"][0]["outcome"] == "linked_existing"
    assert student().source == "trial->payment"


def test_bad_signature_rejected(client):
    r = client.post("/webhooks/razorpay", content=b'{"event":"payment.captured"}',
                    headers={"X-Razorpay-Signature": "nope"})
    assert r.status_code == 400


def test_payment_with_missing_details_surfaces_in_attention(client):
    r = pay(client, parent_email="not-an-email")
    assert r["deliveries"][0]["outcome"] == "invalid"
    att = client.get("/api/admin/attention").json()
    assert len(att["invalid_triggers"]) == 1


def test_reminder_in_quiet_hours_goes_out_at_8am(client):
    set_ist("2026-12-15 17:00")
    pay(client)
    jobs.run_due_jobs()
    # first reminder due 21:00 -> must not go at night, must go 08:00
    jobs.advance(5 * 3600)  # -> 22:00
    assert not sent(step_prefix="form_reminder")
    jobs.advance(10 * 3600)  # -> 08:00 next day
    reminders = sent(role="parent", step_prefix="form_reminder_1")
    assert reminders, "reminder should be sent at 8 AM"
    for n in reminders:
        assert n.sent_at.astimezone(IST).strftime("%H:%M") == "08:00"


def test_escalation_and_stop_after_max(client):
    set_ist("2026-12-15 09:00")
    pay(client)
    jobs.advance(5 * 24 * 3600)
    s = student()
    assert s.escalation_level == 2
    assert s.stage_reminders_sent == 6
    assert len(sent(role="parent", step_prefix="form_reminder")) == 6 * 2  # whatsapp + email
    with session_scope() as db:
        steps = {n.step for n in db.scalars(select(Notification).where(Notification.recipient_role == "cro"))}
    assert {"escalation_call", "stalled"} <= steps
    # every message respected quiet hours
    for n in sent():
        assert 8 <= n.sent_at.astimezone(IST).hour < 20


def test_full_flow_to_active(client):
    set_ist("2026-12-15 10:00")
    pay(client)
    jobs.run_due_jobs()
    detail = client.get(f"/api/admin/students/{student().id}").json()
    form_token = detail["links"]["parent_form"].rsplit("/", 1)[1]
    # parent form view exposes nothing beyond this student's first name
    info = client.get(f"/api/form/{form_token}").json()
    assert set(info) == {"ok", "student_first_name", "parent_name", "student_phone", "expires_at"}
    r = client.post(f"/api/form/{form_token}", json={"grade": "10", "school": "DPS", "city": "Pune",
                                                     "consent": True, "student_phone": "9876500001"})
    assert r.status_code == 200
    assert client.post(f"/api/form/{form_token}", json={}).status_code == 409  # single use
    assert student().stage == Stage.AWAITING_APP_LOGIN
    jobs.run_due_jobs()
    assert {n.recipient_role for n in sent(step_prefix="app_link")} == {"parent", "student"}
    # no more form reminders once the form is in
    with session_scope() as db:
        pending = db.scalars(select(Job).where(Job.kind == "reminder", Job.status == "pending")).all()
        assert all(j.payload["stage"] == Stage.AWAITING_APP_LOGIN for j in pending)

    app_token = client.get(f"/api/admin/students/{student().id}").json()["links"]["app"].rsplit("/", 1)[1]
    h = {"X-App-Token": app_token}
    assert client.post("/api/app/login", headers=h).status_code == 200
    assert student().stage == Stage.IN_APP_ONBOARDING
    answers = {"grade": "10", "exam_prep": "no", "school_focus": ["maths"], "study_hours": "1to3",
               "blocker": ["phone"], "sleep": "6to8", "has_idea": "no", "interests": ["tech"]}
    me = client.get("/api/app/me", headers=h).json()
    while not me["onboarding"]["done"]:
        q = me["onboarding"]["question"]
        assert not q["id"].startswith("exam_") or q["id"] == "exam_prep"
        r = client.post("/api/app/onboarding/answer", headers=h, json={"question_id": q["id"], "value": answers[q["id"]]})
        assert r.status_code == 200, r.text
        me = client.get("/api/app/me", headers=h).json()
    assert student().stage == Stage.ACTIVE


def test_permanent_failure_falls_back_and_alerts(client):
    set_ist("2026-12-15 10:00")
    pay(client, parent_phone="9876543000", parent_email="bounce@example.com")  # invalid number + bouncing email
    jobs.advance(10 * 60)
    with session_scope() as db:
        rows = db.scalars(select(Notification).where(Notification.step == "parent_form_link")).all()
        chans = {(n.channel, n.status) for n in rows}
    assert ("whatsapp", "failed") in chans and ("sms", "failed") in chans  # fallback attempted
    assert ("email", "failed") in chans  # async bounce applied
    assert sent(role="cro", step_prefix="delivery_failed_alert")  # human told
    att = client.get("/api/admin/attention").json()
    assert {f["category"] for f in att["failed_sends"]} >= {"Invalid number", "Bounced email"}


def test_not_on_whatsapp_falls_back_to_sms(client):
    set_ist("2026-12-15 10:00")
    pay(client, parent_phone="9876543111")
    jobs.run_due_jobs()
    jobs.run_due_jobs()
    assert any(n.channel == "sms" for n in sent(role="parent", step_prefix="parent_form_link"))


def test_transient_outage_retries_then_succeeds(client):
    set_ist("2026-12-15 10:00")
    client.put("/api/admin/config", json={"simulation": {"outage": {"whatsapp": True}}})
    pay(client)
    jobs.run_due_jobs()
    client.put("/api/admin/config", json={"simulation": {"outage": {"whatsapp": False}}})
    jobs.advance(10 * 60)
    wa = [n for n in sent(role="parent", step_prefix="parent_form_link") if n.channel == "whatsapp"]
    assert len(wa) == 1 and wa[0].attempts == 2


def test_crash_mid_send_does_not_duplicate(client):
    """Simulate: provider accepted, then process died before we recorded it."""
    set_ist("2026-12-15 10:00")
    pay(client)
    from app import providers
    with session_scope() as db:
        n = db.scalars(select(Notification).where(Notification.channel == "whatsapp")).first()
        providers.send(n.channel, n.recipient_address, n.subject, n.body, n.idempotency_key, {})
        n.status, n.attempts = "sending", 1
        job = db.scalars(select(Job).where(Job.dedupe_key == f"send:{n.id}")).one()
        job.status, job.locked_until = "running", clock.now() - timedelta(seconds=1)  # lease expired
    before = provider_count()
    jobs.run_due_jobs()
    with session_scope() as db:
        n2 = db.get(Notification, n.id)
        assert n2.status == "delivered"
    # only the other two messages (parent email, cro email) were actually sent now
    assert provider_count() == before + 2


def test_pause_cancels_and_resume_restarts(client):
    set_ist("2026-12-15 09:00")
    pay(client)
    jobs.run_due_jobs()
    sid = student().id
    client.post(f"/api/admin/students/{sid}/pause")
    jobs.advance(24 * 3600)
    assert not sent(step_prefix="form_reminder")
    client.post(f"/api/admin/students/{sid}/resume")
    jobs.advance(5 * 3600)
    assert sent(role="parent", step_prefix="form_reminder_1")


def test_manual_resend_is_idempotent_per_request(client):
    set_ist("2026-12-15 10:00")
    pay(client)
    jobs.run_due_jobs()
    sid = student().id
    for _ in range(3):
        client.post(f"/api/admin/students/{sid}/resend", json={"request_id": "click-1"})
    jobs.run_due_jobs()
    assert len(sent(step_prefix="parent_form_link (manual)")) == 2  # whatsapp + email, once


def test_expired_link_is_rejected_and_reminder_reissues(client):
    set_ist("2026-12-15 10:00")
    client.put("/api/admin/config", json={"links": {"form_ttl_hours": 1}})
    pay(client)
    jobs.run_due_jobs()
    old = client.get(f"/api/admin/students/{student().id}").json()["links"]["parent_form"].rsplit("/", 1)[1]
    jobs.advance(4.5 * 3600)  # reminder #1 at 14:00 mints a fresh 1h link
    assert client.get(f"/api/form/{old}").json() == {"ok": False, "error": "expired"}
    new = client.get(f"/api/admin/students/{student().id}").json()["links"]["parent_form"].rsplit("/", 1)[1]
    assert new != old and client.get(f"/api/form/{new}").json()["ok"]


def test_engagement_nudges_and_inactivity_escalation(client, db):
    set_ist("2026-12-15 10:00")
    pay(client)
    with session_scope() as s:
        st = s.scalars(select(Student)).one()
        from app.pipeline import apply_fact
        for f in ("form_submitted_at", "first_login_at", "onboarding_completed_at"):
            apply_fact(s, st, f)
    jobs.advance(3 * 24 * 3600 + 3600)
    assert sent(role="student", step_prefix="study_log_nudge")
    assert sent(role="parent", step_prefix="study_log_nudge_parent")
    assert sent(role="cro", step_prefix="inactivity_escalation")


def test_missed_session_notifies_everyone(client):
    set_ist("2026-12-15 10:00")
    pay(client)
    sid = student().id
    client.post(f"/api/admin/students/{sid}/sessions", json={"in_minutes": 90, "title": "Mentor 1:1"})
    jobs.advance(3 * 3600)
    assert {n.recipient_role for n in sent(step_prefix="session_missed")} == {"student", "parent", "cro"}
    assert sent(role="student", step_prefix="session_reminder")
