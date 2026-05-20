"""
Ensure all application env vars exist on Railway RevenueBringer.
Merges local .env values with documented defaults from .env.example.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

SERVICE = "RevenueBringer"
ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = ROOT / ".env"
RAILWAY_BIN = Path(__import__("os").environ.get("APPDATA", "")) / "npm" / "railway.cmd"

# Keys the app expects (defaults for non-secrets; secrets left empty for dashboard fill-in).
DEFAULTS: dict[str, str] = {
    "PUBLIC_BASE_URL": "https://autoyieldsystems.com",
    "STRIPE_SUCCESS_URL": "https://autoyieldsystems.com/success",
    "STRIPE_CANCEL_URL": "https://autoyieldsystems.com/pricing",
    "INSTANTLY_DOMAIN_WARMUP_ACTIVE": "true",
    "INSTANTLY_PER_INBOX_DAILY_LIMIT": "30",
    "INSTANTLY_TARGET_INBOXES": "5",
    "INSTANTLY_FEED_INTERVAL_MINUTES": "30",
    "INSTANTLY_SYNC_LEAD_BATCH": "10",
    "OUTREACH_DAILY_CAP": "150",
    "OUTREACH_TRANSPORT": "instantly",
    "SOCIAL_OUTREACH_ENABLED": "true",
    "SOCIAL_POSTS_PER_PLATFORM_MIN": "3",
    "SOCIAL_POSTS_PER_PLATFORM_DAILY": "5",
    "SOCIAL_CHECKOUT_URL": "https://autoyieldsystems.com/checkout",
    "REDDIT_SUBREDDIT": "smallbusiness",
    "REDDIT_CLIENT_ID": "",
    "REDDIT_CLIENT_SECRET": "",
    "REDDIT_USERNAME": "",
    "REDDIT_PASSWORD": "",
    "REDDIT_USER_AGENT": "AutoYield/1.0",
    "TWITTER_API_KEY": "",
    "TWITTER_API_SECRET": "",
    "TWITTER_BEARER_TOKEN": "",
    "TWITTER_ACCESS_TOKEN": "",
    "TWITTER_ACCESS_SECRET": "",
    "LINKEDIN_ACCESS_TOKEN": "",
    "LINKEDIN_AUTHOR_URN": "",
    "COLD_CALLER_ENABLED": "true",
    "COLD_CALL_DAILY_LIMIT": "20",
    "COLD_CALL_SPACING_SECONDS": "8",
    "APIFY_GOOGLE_MAPS_ACTOR_ID": "compass/crawler-google-places",
    "VALUE_FIRST_FUNNEL": "true",
    "FREE_HOOK_LEAD_TARGET": "2",
    "AUTOMATION_INTERVAL_SECONDS": "900",
    "DAILY_REPORT_ENABLED": "true",
    "SIMULATE_MODE": "false",
    "VOICE_NOTIFICATION_MODE": "true",
    "SCHEDULER_TIMEZONE": "US/Central",
    "HEALTH_MONITOR_TZ": "America/Chicago",
    "HEALTH_MONITOR_ENABLED": "true",
    "SMTP_HOST": "mail.privateemail.com",
    "SMTP_PORT": "465",
    "SMTP_FROM_EMAIL": "michael@autoyieldagency.com",
    "REPORT_EMAIL_TO": "michael@autoyieldagency.com",
    "REPLY_TO_EMAIL": "michael@autoyieldagency.com",
    "VAPI_CALL_WEBHOOK_URL": "",
    "VAPI_ENABLE_FALLBACK": "true",
    # Vapi-managed number (+15206569314) — used when BYO Telnyx hits transport errors
    "VAPI_FALLBACK_PHONE_NUMBER_ID": "3a4b6640-55f5-413b-b094-12ce83674f16",
    "WEBHOOK_BASE_URL": "https://autoyieldsystems.com",
}


def _parse_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip().strip("\"'")
        if value:
            out[key] = value
    return out


def _railway_vars() -> dict[str, str]:
    proc = subprocess.run(
        [str(RAILWAY_BIN), "variable", "list", "--json", "-s", SERVICE],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr or proc.stdout or "railway list failed")
    return json.loads(proc.stdout or "{}")


def _set_var(key: str, value: str) -> bool:
    proc = subprocess.run(
        [str(RAILWAY_BIN), "variable", "set", f"{key}={value}", "-s", SERVICE],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def main() -> int:
    local = _parse_env(ENV_PATH)
    railway = _railway_vars()
    railway_user = {k: v for k, v in railway.items() if not k.startswith("RAILWAY_")}

    desired = dict(DEFAULTS)
    desired.update(local)
    if local.get("STRIPE_SECRET_KEY") and not desired.get("STRIPE_API_KEY"):
        desired["STRIPE_API_KEY"] = local["STRIPE_SECRET_KEY"]
    if local.get("SMTP_USERNAME"):
        desired.setdefault("SMTP_USER", local["SMTP_USERNAME"])

    added: list[str] = []
    updated: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []

    for key in sorted(desired):
        if key in railway_user:
            skipped.append(key)
            continue
        value = desired[key]
        if not value:
            value = "__SET_ME__"
        if _set_var(key, value):
            added.append(key)
        else:
            failed.append(key)

    print(
        json.dumps(
            {
                "service": SERVICE,
                "railway_count_before": len(railway_user),
                "railway_count_after_estimate": len(railway_user) + len(added),
                "added": added,
                "updated": updated,
                "skipped": len(skipped),
                "failed": failed,
            },
            indent=2,
        )
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
