"""Secure, expiring, per-student links.

raw token = base64url(HMAC-SHA256(SECRET_KEY, nonce)). We store the nonce and
sha256(raw) only. Lookup is by hash, so a DB leak does not leak live links, yet
we can re-derive the raw token to put the *same* link in reminders (old
messages keep working until expiry). 256 bits of entropy, not guessable,
and each token is bound to exactly one student + purpose."""
import base64
import hashlib
import hmac
import secrets
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock, config
from app.models import AccessToken, Student


def _derive(nonce: str) -> str:
    mac = hmac.new(config.SECRET_KEY.encode(), nonce.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).decode().rstrip("=")


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def issue(session: Session, student: Student, purpose: str, ttl_hours: float, revoke_old: bool = False) -> str:
    now = clock.now()
    if revoke_old:
        for t in session.scalars(select(AccessToken).where(
                AccessToken.student_id == student.id, AccessToken.purpose == purpose,
                AccessToken.revoked_at.is_(None))):
            t.revoked_at = now
    nonce = secrets.token_hex(16)
    raw = _derive(nonce)
    session.add(AccessToken(student_id=student.id, purpose=purpose, nonce=nonce, token_hash=_hash(raw),
                            expires_at=now + timedelta(hours=ttl_hours), created_at=now))
    session.flush()
    return raw


def get_or_issue(session: Session, student: Student, purpose: str, ttl_hours: float) -> str:
    """Reuse the live link if there is one, otherwise mint a fresh one (e.g.
    the original expired before a late reminder)."""
    now = clock.now()
    tok = session.scalars(select(AccessToken).where(
        AccessToken.student_id == student.id, AccessToken.purpose == purpose,
        AccessToken.revoked_at.is_(None), AccessToken.used_at.is_(None),
        AccessToken.expires_at > now).order_by(AccessToken.id.desc())).first()
    if tok:
        return _derive(tok.nonce)
    return issue(session, student, purpose, ttl_hours)


def resolve(session: Session, raw: str, purpose: str) -> tuple[AccessToken | None, str | None]:
    tok = session.scalars(select(AccessToken).where(AccessToken.token_hash == _hash(raw or ""))).first()
    if tok is None or tok.purpose != purpose:
        return None, "invalid"
    if tok.revoked_at is not None:
        return tok, "revoked"
    if tok.used_at is not None:
        return tok, "used"
    if tok.expires_at <= clock.now():
        return tok, "expired"
    return tok, None


def form_url(raw: str) -> str:
    return f"{config.PUBLIC_BASE_URL}/onboard/{raw}"


def app_url(raw: str) -> str:
    return f"{config.PUBLIC_BASE_URL}/app/install/{raw}"
