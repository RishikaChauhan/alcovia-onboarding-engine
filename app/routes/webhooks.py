"""Inbound webhooks: Razorpay payments and provider delivery receipts."""
import hashlib
import hmac
import json

from fastapi import APIRouter, Header, HTTPException, Request

from app import config, notify
from app.db import session_scope
from app.pipeline import enroll

router = APIRouter(prefix="/webhooks")

ACCEPTED_EVENTS = {"payment.captured", "order.paid"}


def sign(body: bytes) -> str:
    return hmac.new(config.RAZORPAY_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()


def process_razorpay(body: bytes, signature: str | None, event_id: str | None) -> dict:
    if not signature or not hmac.compare_digest(sign(body), signature):
        raise HTTPException(400, "invalid signature")
    evt = json.loads(body)
    etype = evt.get("event")
    if etype not in ACCEPTED_EVENTS:
        return {"ok": True, "ignored": etype}
    payment = evt["payload"]["payment"]["entity"]
    if payment.get("status") != "captured":
        return {"ok": True, "ignored": f"payment status {payment.get('status')}"}
    # Dedupe on payment id (not event id): payment.captured and order.paid
    # both fire for one payment, and Razorpay retries with the same payment.
    notes = payment.get("notes") or {}
    with session_scope() as s:
        student, outcome = enroll(s, source="payment", external_id=payment["id"], event_type=etype,
                                  data=notes, payload={"event_id": event_id, **evt})
        return {"ok": True, "outcome": outcome, "student_id": student.id if student else None}


@router.post("/razorpay")
async def razorpay_webhook(request: Request, x_razorpay_signature: str | None = Header(None),
                           x_razorpay_event_id: str | None = Header(None)):
    body = await request.body()
    # Always 2xx for duplicates/invalid-details so Razorpay stops retrying;
    # invalid details are recorded and surface in Needs Attention.
    return process_razorpay(body, x_razorpay_signature, x_razorpay_event_id)


@router.post("/provider-status")
async def provider_status(payload: dict):
    """Delivery receipts from SMS/WhatsApp/email providers (normalised)."""
    with session_scope() as s:
        found = notify.apply_provider_status(s, payload["provider_ref"], payload["status"], payload.get("error"))
    return {"ok": found}
