# Alcovia onboarding engine

Take-home for the Founding Engineer role. FastAPI + SQLAlchemy backend, Vue 3 admin page (from CDN, no build step). SMS / WhatsApp / email and Razorpay are mocked.

## Running it
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --port 8000     # then open http://localhost:8000
.venv/bin/python -m pytest -q
```
Uses SQLite (`alcovia.db`). Delete it to start over.

To try it: Simulator tab -> send a payment (set deliveries to 3 to check dedupe) -> open the student in Pipeline. The buttons next to the clock (+4h, -> 8 AM, -> next job) fast forward time so you don't have to wait for reminders. "open as parent" / "open as student" in the student panel open the form and the app.
Test contacts: phone ending 000 = invalid number, ending 111 = not on WhatsApp, email with "bounce" bounces.

## How it works
- Stage isn't stored by hand, it's computed from timestamps (form_submitted_at, first_login_at etc.), so it can't go out of sync.
- Anything scheduled (sends, retries, reminders, nudges) is a row in a `jobs` table, written in the same transaction as the change that caused it, with a unique dedupe key. Restarting the server picks up where it left off.
- Each message has an idempotency key. I mark it `sending` before calling the provider, so after a crash it checks with the provider instead of sending twice.
- Quiet hours (8 AM - 8 PM IST) are checked when a message is queued and again right before it's sent. Messages outside the window move to 8 AM, they don't get dropped.

## Assumptions
- Razorpay checkout sends student/parent details in `notes`. I dedupe on payment id since `payment.captured` and `order.paid` both fire.
- Trial then payment for the same kid (same parent phone + name) links to the existing student instead of starting again.
- Reminders every 4h. After 3 the CRO gets a "call the parent" task, after 6 automated reminders stop and the student is marked stalled. Resume starts again. All of this is editable in Config.
- "Installed" = first login in the app, since an APK can't report its own install.
- Onboarding questions are rule based. A rule can only look at earlier answers, and if an answer changes, answers to questions that no longer apply are removed. Students stay on the question tree version they started with.
- Not done: real providers, OTP login, proper admin auth (just an `ADMIN_TOKEN` header), Postgres only lightly considered (set `DATABASE_URL`).
