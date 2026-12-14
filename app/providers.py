"""Mock SMS / WhatsApp / email providers.

Behaves like a real provider that supports idempotency keys: sending twice
with the same key returns the original message instead of sending again.
Writes in its OWN transaction (it plays an external system).

Deterministic failure rules for demos:
  phone ending 000      -> invalid number (permanent, sms + whatsapp)
  phone ending 111      -> not on WhatsApp (permanent, whatsapp only -> SMS fallback)
  email containing 'invalid' -> rejected (permanent)
  email containing 'bounce'  -> accepted, then bounces ~2 min later (async)
  settings.simulation.outage[channel] -> transient failure (retries)
  settings.simulation.flaky_rate      -> random transient failures
"""
import random
import uuid
from datetime import timedelta

from sqlalchemy import select

from app import clock
from app.db import session_scope
from app.models import ProviderMessage


class TransientError(Exception):
    kind = "transient"


class PermanentError(Exception):
    def __init__(self, kind: str, msg: str):
        super().__init__(msg)
        self.kind = kind


def lookup(idempotency_key: str) -> ProviderMessage | None:
    with session_scope() as s:
        return s.scalars(select(ProviderMessage).where(ProviderMessage.idempotency_key == idempotency_key)).first()


def send(channel: str, to: str, subject: str | None, body: str, idempotency_key: str, sim: dict) -> dict:
    """Returns {"provider_ref", "status": delivered|sent, "async_bounce": bool}."""
    existing = lookup(idempotency_key)
    if existing:
        return {"provider_ref": existing.provider_ref, "status": "delivered", "async_bounce": False, "deduped": True}

    if sim.get("outage", {}).get(channel):
        raise TransientError(f"{channel} provider unavailable (simulated outage)")
    if random.random() < float(sim.get("flaky_rate", 0) or 0):
        raise TransientError(f"{channel} provider timeout (simulated)")

    if channel in ("sms", "whatsapp"):
        if to.endswith("000"):
            raise PermanentError("invalid_number", f"{to} is not a valid mobile number")
        if channel == "whatsapp" and to.endswith("111"):
            raise PermanentError("not_on_whatsapp", f"{to} is not registered on WhatsApp")
    if channel == "email" and "invalid" in to:
        raise PermanentError("invalid_email", f"{to} rejected: mailbox does not exist")

    ref = f"{channel[:2]}_{uuid.uuid4().hex[:12]}"
    with session_scope() as s:
        s.add(ProviderMessage(idempotency_key=idempotency_key, provider_ref=ref, channel=channel, to=to,
                              subject=subject, body=body, created_at=clock.now()))
    bounce = channel == "email" and "bounce" in to
    return {"provider_ref": ref, "status": "sent" if bounce else "delivered", "async_bounce": bounce}


BOUNCE_DELAY = timedelta(minutes=2)
