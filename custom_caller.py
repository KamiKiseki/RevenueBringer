"""
Custom AI voice caller — Telnyx + OpenAI Realtime (no Vapi).

Places outbound calls via Telnyx Call Control, streams audio through
voice_server.py WebSocket bridge to OpenAI Realtime (Elliot / echo voice).

Usage:
    python custom_caller.py              # run 20-call batch
    python custom_caller.py --limit 1    # single test call
    python custom_caller.py --phone +12105551234  # direct dial
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from datetime import datetime, timezone

import requests
from dotenv import load_dotenv

load_dotenv()

from models import CustomCallLog, Lead, get_session, init_db, log_system_event
from outreach import is_suppressed
from vapi_phone import normalize_us_e164

log = logging.getLogger("custom_caller")

TELNYX_API_KEY = os.getenv("TELNYX_API_KEY", "").strip()
TELNYX_CONNECTION_ID = os.getenv("TELNYX_CONNECTION_ID", "").strip()
TELNYX_PHONE_NUMBER = os.getenv("TELNYX_PHONE_NUMBER", "+12103529032").strip()
VOICE_SERVER_URL = os.getenv("VOICE_SERVER_URL", "").strip()

COLD_CALL_NICHES = {"HVAC", "Roofing", "Plumbers", "Auto Body", "Gyms"}
DAILY_LIMIT = int(os.getenv("CUSTOM_CALL_DAILY_LIMIT", "20"))
SPACING_SECONDS = float(os.getenv("CUSTOM_CALL_SPACING_SECONDS", "10"))

_TEST_NAME_MARKERS = (
    "test biz", "test business", "live dial", "fallback dial",
    "ratelimit fix", "live call now",
)


def _ws_url_from_voice_server(base: str) -> str:
    """Convert https://host/voice to wss://host/voice/media-stream."""
    u = base.rstrip("/")
    if u.startswith("https://"):
        return "wss://" + u.removeprefix("https://") + "/media-stream"
    if u.startswith("http://"):
        return "ws://" + u.removeprefix("http://") + "/media-stream"
    return u


def place_telnyx_call(
    to: str,
    *,
    lead_id: int | None = None,
    business_name: str = "",
    niche: str = "",
) -> tuple[bool, str, str | None]:
    if not (TELNYX_API_KEY and TELNYX_CONNECTION_ID):
        return False, "missing_telnyx_config", None

    stream_url = _ws_url_from_voice_server(VOICE_SERVER_URL)
    if not stream_url:
        return False, "missing_voice_server_url", None

    webhook_url = VOICE_SERVER_URL.rstrip("/") + "/webhooks/telnyx"

    payload = {
        "connection_id": TELNYX_CONNECTION_ID,
        "to": to,
        "from": TELNYX_PHONE_NUMBER,
        "webhook_url": webhook_url,
        "stream_url": stream_url,
        "stream_track": "inbound_track",
        "stream_codec": "PCMU",
        "stream_bidirectional_mode": "rtp",
        "stream_bidirectional_codec": "PCMU",
        "stream_bidirectional_sampling_rate": 8000,
        "send_silence_when_idle": True,
        "custom_headers": {
            "X-Lead-Id": str(lead_id or ""),
            "X-Business-Name": (business_name or "")[:80],
            "X-Niche": niche,
        },
        "timeout_secs": 30,
    }

    try:
        resp = requests.post(
            "https://api.telnyx.com/v2/calls",
            headers={
                "Authorization": f"Bearer {TELNYX_API_KEY}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=15,
        )
    except Exception as exc:
        return False, f"request_error:{exc}", None

    if resp.status_code >= 400:
        return False, f"telnyx_{resp.status_code}:{(resp.text or '')[:200]}", None

    data = (resp.json() or {}).get("data") or resp.json() or {}
    call_control_id = data.get("call_control_id") or data.get("id")
    return True, "placed", str(call_control_id) if call_control_id else None


def _already_called_today(session) -> set[int]:
    today_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    rows = (
        session.query(CustomCallLog.lead_id)
        .filter(
            CustomCallLog.lead_id.isnot(None),
            CustomCallLog.call_timestamp >= today_start,
            CustomCallLog.direction == "outbound",
        )
        .distinct()
        .all()
    )
    return {int(r[0]) for r in rows if r[0] is not None}


def eligible_leads(session, *, limit: int) -> list[Lead]:
    called = _already_called_today(session)
    q = (
        session.query(Lead)
        .filter(
            Lead.phone.isnot(None),
            Lead.phone != "",
            Lead.niche.in_(COLD_CALL_NICHES),
        )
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
        name = (lead.business_name or "").strip().lower()
        if any(m in name for m in _TEST_NAME_MARKERS):
            continue
        if not normalize_us_e164(lead.phone):
            continue
        out.append(lead)
    return out


def run_batch(*, limit: int | None = None, phone: str | None = None) -> dict:
    init_db()
    max_calls = limit or DAILY_LIMIT
    placed = 0
    failed = 0
    details: list[dict] = []

    if phone:
        e164 = normalize_us_e164(phone)
        if not e164:
            return {"placed": 0, "failed": 1, "details": [{"phone": phone, "ok": False, "info": "invalid_phone"}]}
        ok, info, ccid = place_telnyx_call(e164, business_name="Direct Dial")
        with get_session() as session:
            session.add(CustomCallLog(
                phone=e164, business_name="Direct Dial",
                outcome="initiated" if ok else "failed",
                telnyx_call_control_id=ccid,
            ))
            session.commit()
        return {
            "placed": 1 if ok else 0,
            "failed": 0 if ok else 1,
            "details": [{"phone": e164, "ok": ok, "info": info, "call_control_id": ccid}],
        }

    with get_session() as session:
        leads = eligible_leads(session, limit=max_calls)
        for lead in leads:
            if placed >= max_calls:
                break

            e164 = normalize_us_e164(lead.phone)
            if not e164:
                failed += 1
                continue

            ok, info, ccid = place_telnyx_call(
                e164,
                lead_id=lead.id,
                business_name=lead.business_name or "",
                niche=lead.niche or "",
            )

            log_entry = CustomCallLog(
                lead_id=lead.id,
                business_name=lead.business_name,
                phone=e164,
                outcome="initiated" if ok else "failed",
                telnyx_call_control_id=ccid,
            )
            session.add(log_entry)

            if ok:
                placed += 1
            else:
                failed += 1

            details.append({
                "lead_id": lead.id,
                "business_name": lead.business_name,
                "phone": e164,
                "ok": ok,
                "info": info,
                "call_control_id": ccid,
            })

            time.sleep(SPACING_SECONDS)

        session.commit()

    try:
        log_system_event(
            source="custom_caller", action="batch",
            detail=f"placed={placed} failed={failed}", level="info",
        )
    except Exception:
        pass

    return {"placed": placed, "failed": failed, "details": details}


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parser = argparse.ArgumentParser(description="Custom AI voice caller (Telnyx + OpenAI Realtime)")
    parser.add_argument("--limit", type=int, default=None, help="Max calls this run")
    parser.add_argument("--phone", type=str, default=None, help="Direct dial a single number (E.164)")
    args = parser.parse_args()
    result = run_batch(limit=args.limit, phone=args.phone)
    print(json.dumps(result, indent=2, default=str))
