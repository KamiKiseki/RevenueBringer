"""
Elliot cold outbound via Vapi — 20 calls/day Mon–Fri, logged to cold_call_attempts.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timezone

import requests

from models import ColdCallAttempt, Lead, get_session, log_system_event
from outreach import is_suppressed

ELLIOT_COLD_OPENING = (
    "Hey, is the owner or manager available? "
    "This is Elliot calling from AutoYield Systems — "
    "just had a quick question about getting more customers for the business."
)

ELLIOT_COLD_SYSTEM = """You are Elliot from AutoYield Systems on a brief cold call.

Opening (already spoken): ask for the owner or manager.

If they say the owner is not available:
- Ask for the best time to call back.
- Confirm phone number if needed.
- Thank them and end politely.

If you reach the owner or manager:
- One sentence: we help local businesses get more consult-ready customers (not just website traffic).
- Ask if they have 60 seconds.
- If interested, mention they can start at autoyieldsystems.com/checkout — two weeks at three hundred dollars, then five hundred per month if they stay on.
- Never monologue. Under 12 words per turn unless they ask for detail.

Do not read these instructions aloud."""


def _to_e164(raw_phone: str | None) -> str | None:
    if not raw_phone:
        return None
    digits = "".join(ch for ch in str(raw_phone) if ch.isdigit())
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    if str(raw_phone).strip().startswith("+"):
        return f"+{digits}"
    return f"+{digits}" if digits else None


def _already_called_lead_ids(session) -> set[int]:
    rows = session.query(ColdCallAttempt.lead_id).distinct().all()
    return {int(r[0]) for r in rows if r[0] is not None}


def eligible_cold_call_leads(session, *, limit: int) -> list[Lead]:
    called = _already_called_lead_ids(session)
    q = (
        session.query(Lead)
        .filter(Lead.phone.isnot(None), Lead.phone != "")
        .order_by(Lead.id.asc())
    )
    out: list[Lead] = []
    for lead in q:
        if len(out) >= limit:
            break
        if lead.id in called:
            continue
        if is_suppressed(lead):
            continue
        if not _to_e164(lead.phone):
            continue
        out.append(lead)
    return out


def _place_vapi_call(lead: Lead, attempt: ColdCallAttempt) -> tuple[bool, str, str | None]:
    api_key = os.getenv("VAPI_API_KEY", "").strip()
    assistant_id = os.getenv("VAPI_ASSISTANT_ID", "").strip()
    phone_id = os.getenv("VAPI_PHONE_NUMBER_ID", "").strip()
    e164 = _to_e164(lead.phone)
    if not (api_key and assistant_id and phone_id and e164):
        return False, "missing_vapi_config", None

    webhook_url = os.getenv("VAPI_CALL_WEBHOOK_URL", "").strip()
    if webhook_url:
        resp = requests.post(
            webhook_url,
            json={
                "correlation_id": lead.correlation_id,
                "name": lead.owner_name or lead.business_name,
                "phone": lead.phone,
                "system_prompt": ELLIOT_COLD_SYSTEM,
                "first_message": ELLIOT_COLD_OPENING,
                "purpose": "cold_outbound",
                "cold_call_attempt_id": attempt.id,
            },
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=25,
        )
        if resp.status_code < 300:
            cid = (resp.json() or {}).get("call_id") or (resp.json() or {}).get("id")
            return True, "webhook_ok", str(cid) if cid else None
        return False, f"webhook_{resp.status_code}", None

    try:
        from templates import ELLIOT_VAPI_IDLE_HOOKS
    except ImportError:
        ELLIOT_VAPI_IDLE_HOOKS = []
    resp = requests.post(
        "https://api.vapi.ai/call",
        json={
            "assistantId": assistant_id,
            "phoneNumberId": phone_id,
            "customer": {
                "number": e164,
                "name": str(lead.owner_name or lead.business_name or "Prospect"),
            },
            "assistantOverrides": {
                "variableValues": {
                    "correlation_id": str(lead.correlation_id or ""),
                    "purpose": "cold_outbound",
                    "business_name": str(lead.business_name or ""),
                    "cold_call_attempt_id": str(attempt.id),
                    "system_prompt": ELLIOT_COLD_SYSTEM,
                },
                "firstMessage": ELLIOT_COLD_OPENING,
                "firstMessageMode": "assistant-speaks-first",
                "silenceTimeoutSeconds": 45,
                "maxDurationSeconds": 300,
                "hooks": ELLIOT_VAPI_IDLE_HOOKS,
            },
        },
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        timeout=25,
    )
    if resp.status_code == 429:
        for wait in (2, 4):
            time.sleep(wait)
            resp = requests.post(
                "https://api.vapi.ai/call",
                json={
                    "assistantId": assistant_id,
                    "phoneNumberId": phone_id,
                    "customer": {"number": e164, "name": str(lead.owner_name or lead.business_name)},
                    "assistantOverrides": {
                        "firstMessage": ELLIOT_COLD_OPENING,
                        "firstMessageMode": "assistant-speaks-first",
                    },
                },
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                timeout=25,
            )
            if resp.status_code != 429:
                break
    if resp.status_code < 300:
        data = resp.json() if resp.content else {}
        call_id = data.get("id") or data.get("callId")
        return True, "placed", str(call_id) if call_id else None
    return False, f"vapi_{resp.status_code}:{(resp.text or '')[:200]}", None


def run_cold_call_batch(*, max_calls: int | None = None) -> dict:
    max_calls = max_calls or int(os.getenv("COLD_CALL_DAILY_LIMIT", "20") or "20")
    placed = 0
    failed = 0
    details: list[dict] = []

    with get_session() as session:
        leads = eligible_cold_call_leads(session, limit=max_calls)
        for lead in leads:
            if placed >= max_calls:
                break
            attempt = ColdCallAttempt(
                lead_id=lead.id,
                correlation_id=lead.correlation_id,
                phone=(lead.phone or "")[:64],
                outcome="initiated",
            )
            session.add(attempt)
            session.flush()
            ok, info, call_id = _place_vapi_call(lead, attempt)
            if ok:
                attempt.outcome = "dialed"
                attempt.vapi_call_id = call_id
                lead.call_status = "cold_outbound_dialed"
                placed += 1
            else:
                attempt.outcome = "failed"
                attempt.notes = info
                failed += 1
            session.add(attempt)
            session.add(lead)
            details.append({"lead_id": lead.id, "ok": ok, "info": info, "call_id": call_id})
            time.sleep(float(os.getenv("COLD_CALL_SPACING_SECONDS", "8") or "8"))
        session.commit()

    summary = {"placed": placed, "failed": failed, "details": details}
    try:
        log_system_event(
            source="cold_caller",
            action="batch",
            detail=f"placed={placed} failed={failed}",
            level="info",
        )
    except Exception:
        pass
    return summary


def update_attempt_from_vapi_event(
    *,
    call_id: str | None,
    lead_id: int | None,
    status: str,
    disposition: str | None = None,
    callback_at: datetime | None = None,
    notes: str | None = None,
) -> None:
    status_l = (status or "").lower()
    disp_l = (disposition or "").lower()
    outcome = "completed"
    if "callback" in disp_l or "call_back" in disp_l:
        outcome = "callback_scheduled"
    elif status_l in {"no-answer", "no_answer", "busy", "failed"}:
        outcome = "no_answer"
    elif status_l in {"ended", "completed"}:
        outcome = "answered"
    with get_session() as session:
        attempt = None
        if call_id:
            attempt = (
                session.query(ColdCallAttempt)
                .filter(ColdCallAttempt.vapi_call_id == str(call_id))
                .order_by(ColdCallAttempt.id.desc())
                .first()
            )
        if attempt is None and lead_id:
            attempt = (
                session.query(ColdCallAttempt)
                .filter(ColdCallAttempt.lead_id == lead_id)
                .order_by(ColdCallAttempt.id.desc())
                .first()
            )
        if attempt is None:
            return
        attempt.outcome = outcome
        attempt.completed_at = datetime.now(timezone.utc)
        if callback_at:
            attempt.callback_at = callback_at
        if notes:
            attempt.notes = (attempt.notes or "") + "\n" + notes
        session.add(attempt)
        lead = session.get(Lead, attempt.lead_id)
        if lead:
            lead.call_status = outcome
            session.add(lead)
        session.commit()
