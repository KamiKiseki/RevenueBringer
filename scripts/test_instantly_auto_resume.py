#!/usr/bin/env python3
"""
End-to-end test: pause Instantly campaign via API, wait 60s, run resume_instantly_sending(), confirm active.

Usage (from repo root, with .env INSTANTLY_API_KEY + INSTANTLY_CAMPAIGN_ID):
  python scripts/test_instantly_auto_resume.py
  python scripts/test_instantly_auto_resume.py --wait 30
  python scripts/test_instantly_auto_resume.py --dry-run   # snapshot only, no pause
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

_root = Path(__file__).resolve().parents[1]
if str(_root) not in sys.path:
    sys.path.insert(0, str(_root))

from dotenv import load_dotenv

load_dotenv(_root / ".env")


def _print_block(title: str, data: dict) -> None:
    print(f"\n=== {title} ===")
    print(json.dumps(data, indent=2, default=str))


def main() -> int:
    parser = argparse.ArgumentParser(description="Test Instantly pause → wait → auto-resume")
    parser.add_argument("--wait", type=int, default=60, help="Seconds to wait between pause and resume")
    parser.add_argument("--dry-run", action="store_true", help="Only print status snapshot; do not pause")
    args = parser.parse_args()

    from instantly_ops import (
        campaign_is_sending,
        instantly_status_snapshot,
        pause_campaign,
        resume_instantly_sending,
    )

    cid = instantly_status_snapshot().get("campaign_id")
    if not cid:
        print("ERROR: INSTANTLY_CAMPAIGN_ID missing in environment")
        return 1

    _print_block("BEFORE (baseline)", instantly_status_snapshot())
    sending_before = campaign_is_sending()
    print(f"campaign_is_sending={sending_before}")

    if args.dry_run:
        print("\n(dry-run: skipping pause/resume)")
        return 0

    pause_result = pause_campaign()
    _print_block("PAUSE API response", pause_result)
    if not pause_result.get("ok"):
        print("ERROR: pause_campaign failed — check API key scopes (campaigns:update)")
        return 1

    _print_block("AFTER PAUSE", instantly_status_snapshot())
    sending_paused = campaign_is_sending()
    print(f"campaign_is_sending={sending_paused}")

    print(f"\nWaiting {args.wait} seconds (simulating overnight pause)...")
    time.sleep(max(1, args.wait))

    _print_block("BEFORE RESUME (resume_instantly_sending)", instantly_status_snapshot())
    resume_result = resume_instantly_sending(trigger="test_script")
    _print_block("RESUME RESULT", resume_result)

    _print_block("AFTER RESUME", instantly_status_snapshot())
    sending_after = campaign_is_sending()
    activate_ok = (resume_result.get("campaign_activate") or {}).get("ok")
    accounts_active = resume_result.get("accounts_active", 0)
    accounts_total = resume_result.get("accounts_total", 0)

    print(f"\ncampaign_is_sending={sending_after}")
    print(f"activate_ok={activate_ok}")
    print(f"accounts_active={accounts_active}/{accounts_total}")

    passed = bool(activate_ok) and sending_after and accounts_active > 0
    if passed:
        print("\nPASS: Campaign and inboxes look active after resume_instantly_sending().")
        return 0

    print("\nFAIL: Resume did not restore an active sending state.")
    if not activate_ok:
        print("  - campaign activate returned ok=False")
    if not sending_after:
        print("  - campaign_is_sending is still False after resume")
    if accounts_active == 0:
        print("  - no active sending accounts")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
