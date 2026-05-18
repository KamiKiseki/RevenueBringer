"""Handle Instantly.ai webhook events (opens, replies, bounces)."""
from __future__ import annotations

from typing import Any

from models import Lead, MessageEvent, MessageStatus, SuppressionEntry, get_session


def _find_lead(session, payload: dict[str, Any]) -> Lead | None:
    cv = payload.get("custom_variables") if isinstance(payload.get("custom_variables"), dict) else {}
    cid = str(payload.get("correlation_id") or cv.get("correlation_id") or "").strip()
    email = (payload.get("lead_email") or payload.get("email") or "").strip().lower()
    lid = str(cv.get("lead_id") or payload.get("lead_id") or "").strip()
    if lid.isdigit():
        row = session.query(Lead).filter(Lead.id == int(lid)).first()
        if row:
            return row
    if cid:
        row = session.query(Lead).filter(Lead.correlation_id == cid).first()
        if row:
            return row
    if email:
        return session.query(Lead).filter(Lead.email == email).first()
    return None


def handle_instantly_webhook(payload: dict[str, Any]) -> dict[str, Any]:
    event_type = str(payload.get("event_type") or payload.get("type") or "").strip().lower()
    if not event_type:
        return {"ok": False, "error": "missing_event_type"}

    with get_session() as session:
        lead = _find_lead(session, payload)
        if lead is None:
            return {"ok": False, "error": "lead_not_found", "event_type": event_type}

        if event_type in {"reply_received", "lead_replied", "reply"}:
            body = (
                payload.get("reply_text")
                or payload.get("reply_text_snippet")
                or payload.get("body")
                or ""
            )
            session.add(
                MessageEvent(
                    correlation_id=lead.correlation_id,
                    lead_id=lead.id,
                    channel="instantly",
                    direction="inbound",
                    status=MessageStatus.REPLIED,
                    subject=(payload.get("reply_subject") or payload.get("email_subject") or "")[:255] or None,
                    body=str(body)[:5000] or None,
                    provider_message_id=str(payload.get("email_id") or payload.get("id") or "")[:255] or None,
                )
            )
            session.commit()
            return {"ok": True, "event": "reply", "lead_id": lead.id}

        if event_type in {"email_opened", "email_opened_first", "opened"}:
            session.add(
                MessageEvent(
                    correlation_id=lead.correlation_id,
                    lead_id=lead.id,
                    channel="instantly",
                    direction="inbound",
                    status=MessageStatus.OPENED,
                    subject=(payload.get("email_subject") or "")[:255] or None,
                    provider_message_id=str(payload.get("email_id") or "")[:255] or None,
                )
            )
            session.commit()
            return {"ok": True, "event": "open", "lead_id": lead.id}

        if event_type in {"email_bounced", "lead_bounced", "bounced"}:
            session.add(
                MessageEvent(
                    correlation_id=lead.correlation_id,
                    lead_id=lead.id,
                    channel="instantly",
                    direction="inbound",
                    status=MessageStatus.FAILED,
                    subject="Instantly bounce",
                    error=str(payload.get("bounce_reason") or payload.get("reason") or "bounced")[:500],
                )
            )
            session.commit()
            return {"ok": True, "event": "bounce", "lead_id": lead.id}

        if event_type in {"lead_unsubscribed", "unsubscribed"}:
            session.add(
                SuppressionEntry(
                    correlation_id=lead.correlation_id,
                    email=lead.email,
                    phone=lead.phone,
                    reason="instantly_unsubscribe",
                    source="instantly_webhook",
                    active=True,
                )
            )
            session.commit()
            return {"ok": True, "event": "unsubscribe", "lead_id": lead.id}

    return {"ok": True, "event": event_type, "ignored": True}
