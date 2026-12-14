"""Process-level settings (env vars). Business rules live in the DB (see settings_store.py)
so ops can change them from the admin panel without a deploy."""
import os

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./alcovia.db")
SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-me")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "rzp_test_webhook_secret")
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "admin")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")
WORKER_ENABLED = os.getenv("WORKER_ENABLED", "1") == "1"
WORKER_POLL_SECONDS = float(os.getenv("WORKER_POLL_SECONDS", "1"))
JOB_LEASE_SECONDS = int(os.getenv("JOB_LEASE_SECONDS", "120"))
