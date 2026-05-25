"""
Outreach group finder — discovers communities across 7 platforms where we can
reach local business owners in San Antonio.

Usage:
    python group_finder.py                # all platforms
    python group_finder.py --platform reddit
    python group_finder.py --report-only  # reprint last report from DB
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

from models import OutreachGroup, get_session, init_db

log = logging.getLogger("group_finder")

CITY = "San Antonio"
STATE = "Texas"

NICHES = [
    "HVAC", "Roofing", "Dental", "Law", "Real Estate",
    "Plumbers", "Auto Body", "Med Spa", "Gyms", "Insurance",
]

REPORT_FILE = Path(__file__).resolve().parent / "group_finder_report.txt"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _upsert(session, *, platform: str, group_name: str, **kwargs) -> OutreachGroup:
    existing = (
        session.query(OutreachGroup)
        .filter(
            OutreachGroup.platform == platform,
            OutreachGroup.group_name == group_name,
        )
        .first()
    )
    if existing:
        for k, v in kwargs.items():
            if v is not None:
                setattr(existing, k, v)
        session.add(existing)
        return existing
    row = OutreachGroup(platform=platform, group_name=group_name, **kwargs)
    session.add(row)
    return row


# ---------------------------------------------------------------------------
# Platform 1 — Facebook (manual search queries)
# ---------------------------------------------------------------------------

def find_facebook(session) -> int:
    queries = [
        f"{CITY} business owners",
        f"{CITY} entrepreneurs",
        f"{CITY} small business",
        f"{STATE} business owners",
        f"{STATE} entrepreneurs",
        f"{STATE} small business network",
    ]
    for niche in NICHES:
        queries.append(f"{CITY} {niche} contractors" if niche not in ("Dental", "Law", "Real Estate", "Med Spa", "Gyms", "Insurance") else f"{CITY} {niche} professionals")

    count = 0
    for q in queries:
        niche = next((n for n in NICHES if n.lower() in q.lower()), "general")
        _upsert(
            session,
            platform="facebook",
            group_name=q,
            group_url=f"https://www.facebook.com/search/groups/?q={q.replace(' ', '%20')}",
            niche=niche,
            city=CITY,
            status="pending_manual_search",
        )
        count += 1
    session.commit()
    log.info("Facebook: %d search queries saved", count)
    return count


# ---------------------------------------------------------------------------
# Platform 2 — Reddit (PRAW)
# ---------------------------------------------------------------------------

_REDDIT_SUBS = [
    ("sanantonio", "general"), ("texas", "general"), ("smallbusiness", "general"),
    ("Entrepreneur", "general"), ("hvac", "HVAC"), ("Roofing", "Roofing"),
    ("Dentistry", "Dental"), ("legaladvice", "Law"), ("realestate", "Real Estate"),
    ("InsuranceAgent", "Insurance"), ("gymowners", "Gyms"), ("Plumbing", "Plumbers"),
    ("AutoBody", "Auto Body"), ("medspa", "Med Spa"),
]


def find_reddit(session) -> int:
    cid = os.getenv("REDDIT_CLIENT_ID", "").strip()
    secret = os.getenv("REDDIT_CLIENT_SECRET", "").strip()
    user = os.getenv("REDDIT_USERNAME", "").strip()
    pw = os.getenv("REDDIT_PASSWORD", "").strip()

    if not (cid and secret):
        log.warning("Reddit: REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET not set — using static list only")
        return _reddit_static(session)

    try:
        import praw  # noqa: F811
    except ImportError:
        log.warning("Reddit: praw not installed (pip install praw) — using static list")
        return _reddit_static(session)

    reddit = praw.Reddit(
        client_id=cid,
        client_secret=secret,
        username=user or None,
        password=pw or None,
        user_agent="AutoYield group_finder/1.0",
    )

    count = 0
    for sub_name, niche in _REDDIT_SUBS:
        try:
            sub = reddit.subreddit(sub_name)
            _ = sub.subscribers  # force fetch
            _upsert(
                session,
                platform="reddit",
                group_name=f"r/{sub.display_name}",
                group_url=f"https://www.reddit.com/r/{sub.display_name}/",
                member_count=sub.subscribers,
                niche=niche,
                city=CITY if sub_name.lower() in ("sanantonio",) else None,
                status="pending",
            )
            count += 1
        except Exception as exc:
            log.warning("Reddit: could not fetch r/%s — %s", sub_name, exc)

    # Search for additional SA-related subs
    try:
        for result in reddit.subreddits.search(f"{CITY} business", limit=10):
            _upsert(
                session,
                platform="reddit",
                group_name=f"r/{result.display_name}",
                group_url=f"https://www.reddit.com/r/{result.display_name}/",
                member_count=result.subscribers,
                niche="general",
                city=CITY,
                status="pending",
            )
            count += 1
    except Exception as exc:
        log.warning("Reddit: subreddit search failed — %s", exc)

    session.commit()
    log.info("Reddit: %d subreddits saved", count)
    return count


def _reddit_static(session) -> int:
    count = 0
    for sub_name, niche in _REDDIT_SUBS:
        _upsert(
            session,
            platform="reddit",
            group_name=f"r/{sub_name}",
            group_url=f"https://www.reddit.com/r/{sub_name}/",
            niche=niche,
            city=CITY if sub_name.lower() in ("sanantonio",) else None,
            status="pending",
        )
        count += 1
    session.commit()
    return count


# ---------------------------------------------------------------------------
# Platform 3 — LinkedIn
# ---------------------------------------------------------------------------

_LINKEDIN_QUERIES = [
    (f"{CITY} business owners", "general"),
    (f"{STATE} entrepreneurs", "general"),
    ("HVAC contractors network", "HVAC"),
    ("Roofing contractors USA", "Roofing"),
    ("Dental professionals network", "Dental"),
    ("Law firm owners group", "Law"),
    ("Real estate investors network", "Real Estate"),
    ("Plumbing contractors group", "Plumbers"),
    ("Auto body shop owners", "Auto Body"),
    ("Med spa owners network", "Med Spa"),
    ("Gym owners and fitness business", "Gyms"),
    ("Insurance agents network", "Insurance"),
    ("Small business owners USA", "general"),
]


def find_linkedin(session) -> int:
    token = os.getenv("LINKEDIN_ACCESS_TOKEN", "").strip()

    if not token:
        log.warning("LinkedIn: LINKEDIN_ACCESS_TOKEN not set — saving search queries as pending")
        return _linkedin_static(session)

    import requests

    count = 0
    for query, niche in _LINKEDIN_QUERIES:
        try:
            resp = requests.get(
                "https://api.linkedin.com/v2/search",
                params={"q": "groups", "keywords": query, "count": 10},
                headers={"Authorization": f"Bearer {token}"},
                timeout=15,
            )
            if resp.status_code == 200:
                for elem in (resp.json().get("elements") or []):
                    name = elem.get("name") or elem.get("title") or query
                    gid = elem.get("id") or ""
                    url = f"https://www.linkedin.com/groups/{gid}/" if gid else ""
                    _upsert(
                        session,
                        platform="linkedin",
                        group_name=name,
                        group_url=url,
                        member_count=elem.get("memberCount"),
                        niche=niche,
                        city=CITY if CITY.lower() in query.lower() else None,
                        status="pending",
                    )
                    count += 1
            else:
                log.warning("LinkedIn API %d for '%s' — saving as pending query", resp.status_code, query)
                _upsert(
                    session, platform="linkedin", group_name=query,
                    group_url=f"https://www.linkedin.com/search/results/groups/?keywords={query.replace(' ', '%20')}",
                    niche=niche, city=CITY if CITY.lower() in query.lower() else None,
                    status="pending_manual_search",
                )
                count += 1
        except Exception as exc:
            log.warning("LinkedIn: request failed for '%s' — %s", query, exc)
            _upsert(
                session, platform="linkedin", group_name=query,
                group_url=f"https://www.linkedin.com/search/results/groups/?keywords={query.replace(' ', '%20')}",
                niche=niche, city=CITY if CITY.lower() in query.lower() else None,
                status="pending_manual_search",
            )
            count += 1

    session.commit()
    log.info("LinkedIn: %d groups/queries saved", count)
    return count


def _linkedin_static(session) -> int:
    count = 0
    for query, niche in _LINKEDIN_QUERIES:
        _upsert(
            session,
            platform="linkedin",
            group_name=query,
            group_url=f"https://www.linkedin.com/search/results/groups/?keywords={query.replace(' ', '%20')}",
            niche=niche,
            city=CITY if CITY.lower() in query.lower() else None,
            status="pending_manual_search",
        )
        count += 1
    session.commit()
    return count


# ---------------------------------------------------------------------------
# Platform 4 — Telegram (Telethon)
# ---------------------------------------------------------------------------

_TELEGRAM_QUERIES = [
    (f"{CITY} business", "general"),
    (f"{STATE} entrepreneurs", "general"),
    ("HVAC contractors", "HVAC"),
    ("roofing contractors", "Roofing"),
    ("real estate investors", "Real Estate"),
    ("dental professionals", "Dental"),
    ("law firm marketing", "Law"),
    ("plumbing business", "Plumbers"),
    ("auto body shop owners", "Auto Body"),
    ("med spa business", "Med Spa"),
    ("gym owners", "Gyms"),
    ("insurance agents", "Insurance"),
    ("small business owners", "general"),
]


def find_telegram(session) -> int:
    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    api_hash = os.getenv("TELEGRAM_API_HASH", "").strip()

    if not (api_id and api_hash):
        log.warning("Telegram: TELEGRAM_API_ID / TELEGRAM_API_HASH not set — saving queries as pending")
        return _telegram_static(session)

    try:
        from telethon.sync import TelegramClient
        from telethon.tl.functions.contacts import SearchRequest
    except ImportError:
        log.warning("Telegram: telethon not installed (pip install telethon) — saving queries as pending")
        return _telegram_static(session)

    count = 0
    try:
        with TelegramClient("group_finder_session", int(api_id), api_hash) as client:
            for query, niche in _TELEGRAM_QUERIES:
                try:
                    result = client(SearchRequest(q=query, limit=20))
                    for chat in result.chats:
                        name = getattr(chat, "title", None) or str(chat.id)
                        username = getattr(chat, "username", None)
                        members = getattr(chat, "participants_count", None)
                        url = f"https://t.me/{username}" if username else ""
                        _upsert(
                            session,
                            platform="telegram",
                            group_name=name,
                            group_url=url,
                            member_count=members,
                            niche=niche,
                            city=CITY if CITY.lower() in query.lower() else None,
                            status="pending",
                        )
                        count += 1
                except Exception as exc:
                    log.warning("Telegram: search '%s' failed — %s", query, exc)
    except Exception as exc:
        log.warning("Telegram: client init failed — %s — falling back to static", exc)
        return _telegram_static(session)

    session.commit()
    log.info("Telegram: %d groups saved", count)
    return count


def _telegram_static(session) -> int:
    count = 0
    for query, niche in _TELEGRAM_QUERIES:
        _upsert(
            session,
            platform="telegram",
            group_name=query,
            group_url=f"https://t.me/s/?q={query.replace(' ', '+')}",
            niche=niche,
            city=CITY if CITY.lower() in query.lower() else None,
            status="pending_manual_search",
        )
        count += 1
    session.commit()
    return count


# ---------------------------------------------------------------------------
# Platform 5 — Discord
# ---------------------------------------------------------------------------

_DISCORD_SERVERS = [
    ("Entrepreneur & Business Owners", "general", "https://disboard.org/search?keyword=entrepreneur"),
    ("Small Business Marketing", "general", "https://disboard.org/search?keyword=small+business"),
    ("Real Estate Investing", "Real Estate", "https://disboard.org/search?keyword=real+estate+investing"),
    ("Home Services Contractors", "HVAC", "https://disboard.org/search?keyword=contractors"),
    ("Roofing & Construction", "Roofing", "https://disboard.org/search?keyword=roofing+construction"),
    ("Dental Practice Owners", "Dental", "https://disboard.org/search?keyword=dental+practice"),
    ("Legal Professionals", "Law", "https://disboard.org/search?keyword=lawyers+legal"),
    ("Gym & Fitness Business", "Gyms", "https://disboard.org/search?keyword=gym+owners"),
    ("Med Spa & Aesthetics", "Med Spa", "https://disboard.org/search?keyword=med+spa"),
    ("Insurance Professionals", "Insurance", "https://disboard.org/search?keyword=insurance+agents"),
    ("Side Hustle & Freelance", "general", "https://disboard.org/search?keyword=side+hustle"),
    ("Lead Generation & Sales", "general", "https://disboard.org/search?keyword=lead+generation"),
]


def find_discord(session) -> int:
    count = 0
    for name, niche, url in _DISCORD_SERVERS:
        _upsert(
            session,
            platform="discord",
            group_name=name,
            group_url=url,
            niche=niche,
            status="pending_manual_search",
        )
        count += 1
    session.commit()
    log.info("Discord: %d server search links saved", count)
    return count


# ---------------------------------------------------------------------------
# Platform 6 — Nextdoor (manual neighborhoods)
# ---------------------------------------------------------------------------

_NEXTDOOR_NEIGHBORHOODS = [
    "Alamo Heights", "Stone Oak", "Helotes", "Boerne", "Leon Valley",
    "Converse", "Universal City", "Shavano Park", "Terrell Hills",
    "Castle Hills", "Balcones Heights", "Olmos Park", "Windcrest",
    "Live Oak", "Schertz", "Cibolo", "New Braunfels", "Selma",
    "Garden Ridge", "Fair Oaks Ranch",
]


def find_nextdoor(session) -> int:
    count = 0
    for hood in _NEXTDOOR_NEIGHBORHOODS:
        _upsert(
            session,
            platform="nextdoor",
            group_name=hood,
            group_url="https://nextdoor.com/",
            niche="general",
            city=f"{CITY} / {hood}",
            status="pending_manual",
        )
        count += 1
    session.commit()
    log.info("Nextdoor: %d neighborhoods saved", count)
    return count


# ---------------------------------------------------------------------------
# Platform 7 — WhatsApp (manual search queries)
# ---------------------------------------------------------------------------

_WHATSAPP_QUERIES = [
    (f"{CITY} business owners", "general"),
    (f"{CITY} entrepreneurs", "general"),
    (f"{STATE} small business network", "general"),
    (f"{CITY} contractors group", "HVAC"),
    (f"{CITY} real estate investors", "Real Estate"),
    (f"{CITY} home services", "Plumbers"),
    ("local business owners networking", "general"),
]
for _n in NICHES:
    _WHATSAPP_QUERIES.append((f"{CITY} {_n} group", _n))


def find_whatsapp(session) -> int:
    count = 0
    for query, niche in _WHATSAPP_QUERIES:
        _upsert(
            session,
            platform="whatsapp",
            group_name=query,
            group_url=f"https://www.google.com/search?q={query.replace(' ', '+')}+whatsapp+group+invite",
            niche=niche,
            city=CITY,
            status="pending_manual",
        )
        count += 1
    session.commit()
    log.info("WhatsApp: %d search queries saved", count)
    return count


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

PLATFORM_FINDERS = {
    "facebook": find_facebook,
    "reddit": find_reddit,
    "linkedin": find_linkedin,
    "telegram": find_telegram,
    "discord": find_discord,
    "nextdoor": find_nextdoor,
    "whatsapp": find_whatsapp,
}


def generate_report(session) -> str:
    from sqlalchemy import func

    lines: list[str] = []
    lines.append("=" * 60)
    lines.append("  AutoYield — Outreach Group Finder Report")
    lines.append(f"  Generated: {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}")
    lines.append("=" * 60)

    # Per-platform totals
    rows = (
        session.query(OutreachGroup.platform, func.count(OutreachGroup.id))
        .group_by(OutreachGroup.platform)
        .order_by(func.count(OutreachGroup.id).desc())
        .all()
    )
    lines.append("\n--- Groups found per platform ---")
    total = 0
    for plat, cnt in rows:
        lines.append(f"  {plat:<12} {cnt:>4}")
        total += cnt
    lines.append(f"  {'TOTAL':<12} {total:>4}")

    # Top 10 by member count
    top = (
        session.query(OutreachGroup)
        .filter(OutreachGroup.member_count.isnot(None))
        .order_by(OutreachGroup.member_count.desc())
        .limit(10)
        .all()
    )
    if top:
        lines.append("\n--- Top 10 largest groups (by member count) ---")
        for i, g in enumerate(top, 1):
            lines.append(
                f"  {i:>2}. [{g.platform}] {g.group_name}  "
                f"— {g.member_count:,} members  ({g.niche})"
            )

    # Recommended targets: groups with member counts, sorted by count desc
    targets = (
        session.query(OutreachGroup)
        .filter(OutreachGroup.status.in_(["pending", "pending_manual_search", "pending_manual"]))
        .order_by(
            OutreachGroup.member_count.desc().nullslast(),
            OutreachGroup.platform.asc(),
        )
        .limit(25)
        .all()
    )
    if targets:
        lines.append("\n--- Recommended targets (top 25, sorted by size & relevance) ---")
        for i, g in enumerate(targets, 1):
            mc = f"{g.member_count:,} members" if g.member_count else "unknown size"
            lines.append(
                f"  {i:>2}. [{g.platform}] {g.group_name}  — {mc}  ({g.niche})  [{g.status}]"
            )

    # Per-niche breakdown
    niche_rows = (
        session.query(OutreachGroup.niche, func.count(OutreachGroup.id))
        .group_by(OutreachGroup.niche)
        .order_by(func.count(OutreachGroup.id).desc())
        .all()
    )
    if niche_rows:
        lines.append("\n--- Groups per niche ---")
        for niche, cnt in niche_rows:
            lines.append(f"  {niche or 'unknown':<16} {cnt:>4}")

    lines.append("\n" + "=" * 60)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def run(*, platforms: list[str] | None = None, report_only: bool = False) -> str:
    init_db()

    with get_session() as session:
        if not report_only:
            targets = platforms or list(PLATFORM_FINDERS.keys())
            for name in targets:
                fn = PLATFORM_FINDERS.get(name)
                if fn is None:
                    log.warning("Unknown platform: %s", name)
                    continue
                try:
                    fn(session)
                except Exception:
                    log.exception("Error scanning %s", name)

        report = generate_report(session)

    REPORT_FILE.write_text(report, encoding="utf-8")
    return report


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    parser = argparse.ArgumentParser(description="Find outreach groups across 7 platforms")
    parser.add_argument("--platform", type=str, default=None, help="Single platform to scan")
    parser.add_argument("--report-only", action="store_true", help="Just regenerate report from DB")
    args = parser.parse_args()

    platforms = [args.platform] if args.platform else None
    report = run(platforms=platforms, report_only=args.report_only)
    print(report)
