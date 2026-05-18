"""Register outreach, Instantly, social, and cold-call jobs on the health monitor scheduler."""
from __future__ import annotations

import os


def register_ops_jobs(scheduler, tz) -> None:
    from apscheduler.triggers.cron import CronTrigger
    from apscheduler.triggers.interval import IntervalTrigger

    def _instantly_feed():
        try:
            from outreach import feed_queued_leads_to_instantly

            n = feed_queued_leads_to_instantly()
            print(f"[ops] Instantly feed: {n} leads queued")
        except Exception as exc:
            print(f"[ops] Instantly feed failed: {exc}")

    def _instantly_maintain():
        try:
            from instantly_ops import run_instantly_maintenance

            run_instantly_maintenance()
        except Exception as exc:
            print(f"[ops] Instantly maintenance failed: {exc}")

    def _social():
        if os.getenv("SOCIAL_OUTREACH_ENABLED", "true").strip().lower() in {"0", "false", "no"}:
            return
        try:
            from social_outreach import run_scheduled_social_posts

            run_scheduled_social_posts()
        except Exception as exc:
            print(f"[ops] Social outreach failed: {exc}")

    def _cold_calls():
        if os.getenv("COLD_CALLER_ENABLED", "true").strip().lower() in {"0", "false", "no"}:
            return
        try:
            from cold_caller import run_cold_call_batch

            run_cold_call_batch()
        except Exception as exc:
            print(f"[ops] Cold caller failed: {exc}")

    scheduler.add_job(
        _instantly_maintain,
        CronTrigger(hour="6,18", minute=0, timezone=tz),
        id="instantly_maintenance",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _instantly_feed,
        IntervalTrigger(minutes=int(os.getenv("INSTANTLY_FEED_INTERVAL_MINUTES", "30") or "30")),
        id="instantly_feed_leads",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _social,
        CronTrigger(
            day_of_week="mon-fri",
            hour="10,13,16",
            minute=15,
            timezone=tz,
        ),
        id="social_outreach",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(
        _cold_calls,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=0, timezone=tz),
        id="cold_call_batch",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    print("[ops_scheduler] Registered Instantly feed/maintenance, social, and cold-call jobs.")
