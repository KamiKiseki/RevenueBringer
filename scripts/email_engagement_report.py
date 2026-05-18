"""Report outbound volume, opens, replies, and Instantly push health from Postgres."""
from __future__ import annotations

import json
import sys
from pathlib import Path

_root = Path(__file__).resolve().parents[1]
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

from dotenv import load_dotenv

load_dotenv(_root / ".env")

from sqlalchemy import func

from models import Lead, LeadStatus, MessageEvent, MessageStatus, get_session, init_db
from tracking import count_verified_replies, verified_inbound_reply_clause


def main() -> None:
    init_db()
    with get_session() as session:
        by_channel = (
            session.query(MessageEvent.channel, MessageEvent.status, func.count(MessageEvent.id))
            .filter(MessageEvent.direction == "outbound")
            .group_by(MessageEvent.channel, MessageEvent.status)
            .all()
        )
        instantly_sent = (
            session.query(MessageEvent)
            .filter(
                MessageEvent.channel == "instantly",
                MessageEvent.direction == "outbound",
                MessageEvent.status == MessageStatus.SENT,
            )
            .count()
        )
        instantly_failed = (
            session.query(MessageEvent)
            .filter(
                MessageEvent.channel == "instantly",
                MessageEvent.direction == "outbound",
                MessageEvent.status == MessageStatus.FAILED,
            )
            .count()
        )
        opened = session.query(MessageEvent).filter(MessageEvent.status == MessageStatus.OPENED).count()
        all_replied = (
            session.query(MessageEvent)
            .filter(MessageEvent.status == MessageStatus.REPLIED, MessageEvent.direction == "inbound")
            .count()
        )
        verified = count_verified_replies(session)
        queued = session.query(Lead).filter(Lead.status == LeadStatus.QUEUED).count()
        emailed = session.query(Lead).filter(Lead.status == LeadStatus.EMAILED).count()
        recent_fail = (
            session.query(MessageEvent)
            .filter(
                MessageEvent.channel == "instantly",
                MessageEvent.status == MessageStatus.FAILED,
            )
            .order_by(MessageEvent.id.desc())
            .limit(5)
            .all()
        )
        queued_no_email = (
            session.query(Lead)
            .filter(Lead.status == LeadStatus.QUEUED, (Lead.email == None) | (Lead.email == ""))  # noqa: E711
            .count()
        )
    return {
        "leads_queued": queued,
        "leads_queued_missing_email": queued_no_email,
        "leads_emailed_status": emailed,
        "outbound_by_channel_status": [
            {"channel": c, "status": s.value if hasattr(s, "value") else str(s), "count": n}
            for c, s, n in by_channel
        ],
        "instantly_push_sent": instantly_sent,
        "instantly_push_failed": instantly_failed,
        "opened_events_in_db": opened,
        "inbound_replies_all": all_replied,
        "inbound_replies_verified": verified,
        "recent_instantly_failures": [
            {"error": (e.error or "")[:200], "subject": e.subject} for e in recent_fail
        ],
    }


def main() -> None:
    print(json.dumps(collect_engagement(), indent=2))


if __name__ == "__main__":
    main()
