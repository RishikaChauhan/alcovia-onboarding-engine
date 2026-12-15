# per-student links. token = hmac(secret, nonce); we only store the nonce and
# a sha256 of the token, and can rebuild the same link for reminders.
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
    # reuse current link if still valid, else make a new one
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
