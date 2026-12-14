# Alcovia – Zero-Touch Onboarding & Engagement Engine

FastAPI + SQLAlchemy backend, a durable job queue stored in the database, and a Vue 3 admin panel.
The SMS, WhatsApp, email and Razorpay providers are mocked.

## Run
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --port 8000      # open http://localhost:8000
.venv/bin/python -m pytest -q                     # 27 tests: idempotency, quiet hours, retries, crash recovery, decision model
```
**Demo:** go to **Simulator**, send a payment (set "deliver N times" to 3 to test de-duplication), then open the student from **Pipeline**.
Use the clock buttons in the header (**+4h**, **→ 8 AM**, **→ next job**) to fast-forward. In the student drawer, *open as parent* is the form link and *open as student* is the app link.
Contacts that trigger failures: a phone ending in `000` is an invalid number, a phone ending in `111` is not on WhatsApp, and an email containing `bounce` bounces.

## Design in one paragraph
A stage is never set by hand. It is **derived from fact timestamps** (form submitted, first login and so on), so the stage the admin sees always matches what happened.
Every time-based action (sends, retries, reminders, nudges) is a row in the `jobs` table. Each job is written in the same transaction as the state change that caused it, has a unique `dedupe_key`, and is claimed under a lease, so a restart loses nothing and duplicates nothing.
Each message has a deterministic idempotency key. Before calling the provider, the row is marked `sending` and committed. After a crash, the system asks the provider for that key instead of sending again.
Quiet hours are enforced twice, when a message is queued and again when it is sent, using `zoneinfo` in Asia/Kolkata, so the server's own timezone does not matter.

## Assumptions
- The Razorpay checkout passes the student and parent details in `notes`. De-duplication uses the **payment id**, because `payment.captured` and `order.paid` both fire for one payment. A payment with unusable details is recorded and shown in *Needs attention*.
- A trial followed by a payment for the same child (same parent phone and name) is linked to the existing student, and onboarding is not restarted.
- Quiet hours apply to every message, including those to CROs. An admin can override them for a manual resend.
- **Escalation defaults:** a reminder every 4 h (at most 3 a day inside the send window). After the 3rd unanswered reminder (about 1 day), the CRO gets a "call the parent" task. After the 6th (about 2 days), automated reminders stop and the student is marked stalled, because more messages would erode trust. *Resume* starts a fresh cycle.
- **"Installed" means the first authenticated app login.** A sideloaded APK cannot report its install. The link carries a per-student token, the app receives it through a deep link, and the first `/api/app/login` call is the fact. Opening the install page is tracked separately as a weaker signal.
- **Decision model:** rule-based. Each question or content card has `show_if` rules that can only refer to *earlier* questions. Any rule that depends on an unanswered question counts as false. Students stay on the tree version they started with. An LLM would only summarise or tag free-text answers (for example, "describe your idea") and help admins draft questions. Branching and eligibility stay as rules.
- Tested on SQLite. To use Postgres, set `DATABASE_URL` and install `psycopg`. With several workers, add `SKIP LOCKED`.
- Left out of v1: real providers and their delivery webhooks (the endpoint exists), OTP login, per-parent quiet hours, admin authentication beyond one token (`ADMIN_TOKEN`), and LLM tagging.
