"""Shared inbound reply handling for webhooks and IMAP polling."""
from __future__ import annotations

from typing import Any

from sqlalchemy import func

from models import (
    FollowUpJob,
    Lead,
    LeadStatus,
    MessageEvent,
    MessageStatus,
    SuppressionEntry,
    get_session,
    log_system_event,
)


def _is_optout(body: str) -> bool:
    lower = (body or "").lower()
    return any(x in lower for x in ("stop", "unsubscribe", "opt out", "do not contact"))


def _find_lead(session, *, email: str | None, correlation_id: str | None, phone: str | None) -> Lead | None:
    if correlation_id:
        row = session.query(Lead).filter(Lead.correlation_id == correlation_id.strip()).first()
        if row:
            return row
    if email:
        normalized = email.strip().lower()
        row = (
            session.query(Lead)
            .filter(func.lower(Lead.email) == normalized)
            .first()
        )
        if row:
            return row
    if phone:
        row = session.query(Lead).filter(Lead.phone == phone.strip()).first()
        if row:
            return row
    return None


def _trigger_elliot(lead: Lead, body: str, email: str | None) -> bool:
    """Lazy import from server to reuse Vapi wiring."""
    from server import _trigger_vapi_call, _vapi_concise_instruction, _append_lead_log, _record_error, _stamp

    if not (lead.phone or "").strip():
        return False
    try:
        prompt = _vapi_concise_instruction(lead, "email_reply")
        ok = _trigger_vapi_call(lead, prompt, purpose="email_reply")
        log_system_event(
            source="vapi",
            action="trigger_from_email_reply",
            detail=(
                f"timestamp={_stamp()} email={email or lead.email or ''} phone={lead.phone or ''} "
                f"status={'success' if ok else 'failed'}"
            ),
            level="info" if ok else "warn",
            correlation_id=lead.correlation_id,
        )
        if not ok:
            _append_lead_log(lead, "CALL", "Vapi trigger returned false for email reply")
        return ok
    except Exception as exc:
        _append_lead_log(lead, "CALL", f"Vapi trigger error from email reply: {exc}")
        _record_error("vapi", "trigger_from_email_reply", exc, correlation_id=lead.correlation_id)
        return False


def process_inbound_reply(
    *,
    email: str | None = None,
    body: str = "",
    correlation_id: str | None = None,
    phone: str | None = None,
    provider_message_id: str | None = None,
    channel: str = "email",
    source: str = "webhook",
) -> dict[str, Any]:
    """
    Log reply, mark lead replied, cancel follow-ups, trigger Elliot when appropriate.
  """
    from server import _append_lead_log

    body = (body or "").strip()
    is_optout = _is_optout(body)

    with get_session() as session:
        if provider_message_id:
            dup = (
                session.query(MessageEvent)
                .filter(MessageEvent.provider_message_id == provider_message_id)
                .first()
            )
            if dup:
                return {"ok": True, "skipped": "duplicate", "provider_message_id": provider_message_id}

        lead = _find_lead(session, email=email, correlation_id=correlation_id, phone=phone)
        if lead is None:
            return {"ok": False, "error": "lead_not_found", "email": email}

        session.add(
            MessageEvent(
                correlation_id=lead.correlation_id,
                lead_id=lead.id,
                channel=channel,
                direction="inbound",
                status=MessageStatus.REPLIED,
                body=body[:5000] or None,
                provider_message_id=provider_message_id,
            )
        )
        lead.status = LeadStatus.REPLIED
        _append_lead_log(lead, "REPLY", f"Inbound reply via {source}")
        session.add(lead)

        session.query(FollowUpJob).filter(
            FollowUpJob.lead_id == lead.id,
            FollowUpJob.status == "pending",
        ).update({"status": "cancelled"}, synchronize_session=False)

        log_system_event(
            source="reply",
            action="inbound_reply",
            detail=f"source={source} email={email or lead.email or ''} optout={is_optout}",
            level="info",
            correlation_id=lead.correlation_id,
        )

        vapi_ok = False
        if not is_optout:
            vapi_ok = _trigger_elliot(lead, body, email)

        if is_optout:
            session.add(
                SuppressionEntry(
                    correlation_id=lead.correlation_id,
                    email=lead.email,
                    phone=lead.phone,
                    reason="opt_out_keyword",
                    source="inbound_reply",
                    active=True,
                )
            )
            _append_lead_log(lead, "COMPLIANCE", "Auto-suppressed from STOP/UNSUBSCRIBE keyword")
            session.add(lead)

        session.commit()
        return {
            "ok": True,
            "lead_id": lead.id,
            "optout": is_optout,
            "vapi_triggered": vapi_ok,
            "marked_replied": True,
        }
