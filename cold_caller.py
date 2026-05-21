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
from vapi_phone import (
    elliot_voicemail_instructions,
    normalize_us_e164,
    place_vapi_outbound_call,
    vapi_customer_name,
)
from templates import ELLIOT_IVR_NAVIGATION_INSTRUCTIONS

ELLIOT_COLD_OPENING = (
    "Hey, how's it going? This is Elliot — did I catch you at an okay time?"
)

ELLIOT_COLD_SYSTEM = (
    """You are Elliot from AutoYield Systems on a brief cold call.

First line already spoken: greet and ask if it's an okay time.

If they say yes or it's okay:
- Say you work with AutoYield Systems and help local businesses in San Antonio get more customers automatically.
- Ask if that's something the owner or manager would want to hear about real quick.

If they say no or it's a bad time:
- Ask for a better time to call back. Thank them and end politely.

If you reach the owner or manager:
- Keep responses under 12 words per turn unless they ask for detail.
- If interested, mention autoyieldsystems.com/checkout — two weeks at three hundred dollars, then five hundred per month if they stay on.

Never monologue. Do not read these instructions aloud."""
    + "\n\n"
    + ELLIOT_IVR_NAVIGATION_INSTRUCTIONS
    + "\n\n"
    + "{voicemail_block}"
)


def _cold_call_system_prompt() -> str:
    return ELLIOT_COLD_SYSTEM.format(voicemail_block=elliot_voicemail_instructions())

_TEST_NAME_MARKERS = ("test biz", "test business", "live dial", "fallback dial", "ratelimit fix", "live call now")


def _is_internal_test_lead(lead: Lead) -> bool:
    name = (lead.business_name or "").strip().lower()
    return any(m in name for m in _TEST_NAME_MARKERS)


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
        if _is_internal_test_lead(lead):
            continue
        if not normalize_us_e164(lead.phone):
            continue
        out.append(lead)
    return out


def _place_vapi_call(lead: Lead, attempt: ColdCallAttempt) -> tuple[bool, str, str | None]:
    api_key = os.getenv("VAPI_API_KEY", "").strip()
    e164 = normalize_us_e164(lead.phone)
    if not (api_key and e164):
        return False, "missing_vapi_config_or_invalid_phone", None

    webhook_url = os.getenv("VAPI_CALL_WEBHOOK_URL", "").strip()
    if webhook_url and webhook_url != "__SET_ME__":
        resp = requests.post(
            webhook_url,
            json={
                "correlation_id": lead.correlation_id,
                "name": vapi_customer_name(lead.owner_name, lead.business_name),
                "phone": e164,
                "system_prompt": _cold_call_system_prompt(),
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

    return place_vapi_outbound_call(
        e164=e164,
        customer_name=vapi_customer_name(lead.owner_name, lead.business_name),
        first_message=ELLIOT_COLD_OPENING,
        purpose="cold_outbound",
        correlation_id=str(lead.correlation_id or ""),
        business_name=str(lead.business_name or ""),
        system_prompt=_cold_call_system_prompt(),
        extra_variables={"cold_call_attempt_id": str(attempt.id)},
        hooks=ELLIOT_VAPI_IDLE_HOOKS,
        api_key=api_key,
    )


def run_cold_call_batch(*, max_calls: int | None = None, limit: int | None = None) -> dict:
    max_calls = limit or max_calls or int(os.getenv("COLD_CALL_DAILY_LIMIT", "20") or "20")
    placed = 0
    failed = 0
    details: list[dict] = []

    with get_session() as session:
        leads = eligible_cold_call_leads(session, limit=max_calls)
        for lead in leads:
            if placed >= max_calls:
                break
            e164 = normalize_us_e164(lead.phone)
            if e164 and lead.phone != e164:
                lead.phone = e164
            attempt = ColdCallAttempt(
                lead_id=lead.id,
                correlation_id=lead.correlation_id,
                phone=(e164 or lead.phone or "")[:64],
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
            details.append(
                {
                    "lead_id": lead.id,
                    "business_name": lead.business_name,
                    "phone": e164 or lead.phone,
                    "ok": ok,
                    "info": info,
                    "call_id": call_id,
                }
            )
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


if __name__ == "__main__":
    import argparse
    import json

    from dotenv import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser(description="Run Elliot cold call batch")
    parser.add_argument("--limit", type=int, default=None, help="Max calls this run (e.g. 1 for test)")
    args = parser.parse_args()
    print(json.dumps(run_cold_call_batch(limit=args.limit), indent=2, default=str))
