"""
Instantly.ai v2 helpers: account limits, campaign health, lead push diagnostics.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import requests

INSTANTLY_BASE = "https://api.instantly.ai/api/v2"


def _normalize_campaign_id(campaign_id: str | None = None) -> str:
    raw = (campaign_id or os.getenv("INSTANTLY_CAMPAIGN_ID", "")).strip()
    if "/" in raw:
        raw = raw.split("/", 1)[0].strip()
    return raw


def _headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}


def instantly_request(
    method: str,
    path: str,
    *,
    api_key: str | None = None,
    json_body: dict | None = None,
    params: dict | None = None,
    timeout: int = 30,
) -> tuple[int, Any]:
    key = (api_key or os.getenv("INSTANTLY_API_KEY", "")).strip()
    if not key:
        return 0, {"error": "missing_api_key"}
    url = path if path.startswith("http") else f"{INSTANTLY_BASE}{path}"
    header_options = [
        _headers(key),
        {"Authorization": key, "Content-Type": "application/json"},
        {"X-Api-Key": key, "Content-Type": "application/json"},
        {"x-api-key": key, "Content-Type": "application/json"},
    ]
    last_status = 0
    last_body: Any = None
    for hdr in header_options:
        resp = requests.request(method, url, headers=hdr, json=json_body, params=params, timeout=timeout)
        try:
            body = resp.json()
        except Exception:
            body = (resp.text or "").strip()
        if resp.status_code < 300:
            return resp.status_code, body
        last_status = resp.status_code
        last_body = body
    return last_status, last_body


def _unwrap_list(body: Any) -> list[dict]:
    if isinstance(body, list):
        return [x for x in body if isinstance(x, dict)]
    if isinstance(body, dict):
        for key in ("items", "data", "accounts", "results"):
            val = body.get(key)
            if isinstance(val, list):
                return [x for x in val if isinstance(x, dict)]
        if "email" in body:
            return [body]
    return []


def list_accounts() -> list[dict[str, Any]]:
    status, body = instantly_request("GET", "/accounts", params={"limit": 100})
    if status >= 300:
        return []
    return _unwrap_list(body)


def _api_probe() -> dict[str, Any]:
    """Quick auth check for ops reporting."""
    status, body = instantly_request("GET", "/accounts", params={"limit": 1})
    return {"status": status, "body": body if status >= 300 else "ok"}


def _account_is_active(status: Any) -> bool:
    if status is True:
        return True
    if status is None:
        return False
    s = str(status).strip().lower()
    return s in {"1", "active", "connected", "ok"}


def _campaign_status_label(campaign: dict[str, Any]) -> str:
    if not campaign:
        return "unknown"
    for key in ("status", "campaign_status", "state"):
        if key in campaign and campaign[key] is not None:
            return str(campaign[key])
    return "unknown"


def get_campaign(campaign_id: str | None = None) -> dict[str, Any]:
    cid = (campaign_id or os.getenv("INSTANTLY_CAMPAIGN_ID", "")).strip()
    if not cid:
        return {}
    status, body = instantly_request("GET", f"/campaigns/{cid}")
    if status >= 300 or not isinstance(body, dict):
        return {}
    return body.get("data") if isinstance(body.get("data"), dict) else body


def sync_sending_limits(
    *,
    daily_limit: int | None = None,
    disable_slow_ramp: bool = True,
    resume_paused: bool = True,
    resume_all_non_active: bool = False,
) -> dict[str, Any]:
    """
    Raise per-inbox daily_limit (default 30), disable slow ramp, resume paused accounts.
    """
    daily_limit = daily_limit or int(os.getenv("INSTANTLY_PER_INBOX_DAILY_LIMIT", "30") or "30")
    report: dict[str, Any] = {
        "daily_limit_target": daily_limit,
        "accounts": [],
        "errors": [],
        "updated": 0,
        "resumed": 0,
    }
    accounts = list_accounts()
    report["account_count"] = len(accounts)
    for acct in accounts:
        email = (acct.get("email") or "").strip()
        if not email:
            continue
        row: dict[str, Any] = {
            "email": email,
            "status": acct.get("status"),
            "daily_limit_before": acct.get("daily_limit"),
            "enable_slow_ramp_before": acct.get("enable_slow_ramp"),
        }
        patch: dict[str, Any] = {"daily_limit": daily_limit}
        if disable_slow_ramp:
            patch["enable_slow_ramp"] = False
            warmup = dict(acct.get("warmup") or {})
            warmup["increment"] = "disabled"
            warmup["limit"] = daily_limit
            patch["warmup"] = warmup
        from urllib.parse import quote

        status, body = instantly_request("PATCH", f"/accounts/{quote(email, safe='')}", json_body=patch)
        row["patch_status"] = status
        row["patch_ok"] = status < 300
        if status < 300:
            report["updated"] += 1
        else:
            report["errors"].append(f"{email}: {body}")
        st = acct.get("status")
        should_resume = False
        if resume_paused:
            if resume_all_non_active:
                should_resume = not _account_is_active(st)
            else:
                should_resume = st in {2, 3, "2", "3", "paused", "Paused", "PAUSED"}
        if should_resume:
            r_status, r_body = instantly_request("POST", f"/accounts/{quote(email, safe='')}/resume")
            row["resume_status"] = r_status
            row["resume_body"] = r_body if r_status >= 300 else "ok"
            if r_status < 300:
                report["resumed"] += 1
        report["accounts"].append(row)
    return report


def resume_instantly_sending(campaign_id: str | None = None, *, trigger: str = "manual") -> dict[str, Any]:
    """Resume paused inboxes and re-activate campaign so sending is not stuck paused."""
    cid = _normalize_campaign_id(campaign_id)
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    camp_before = get_campaign(cid) if cid else {}
    limits = sync_sending_limits(resume_paused=True, resume_all_non_active=True)
    activated = activate_campaign(cid)
    camp_after = get_campaign(cid) if cid else {}
    accounts = list_accounts()
    active_count = sum(1 for a in accounts if _account_is_active(a.get("status")))
    summary = {
        "trigger": trigger,
        "timestamp": ts,
        "campaign_id": cid,
        "campaign_status_before": _campaign_status_label(camp_before),
        "campaign_status_after": _campaign_status_label(camp_after),
        "limits": limits,
        "campaign_activate": activated,
        "accounts_total": len(accounts),
        "accounts_active": active_count,
    }
    print(
        f"[ops] Instantly resume @ {ts} trigger={trigger} campaign_id={cid or 'missing'} "
        f"campaign_status {summary['campaign_status_before']} -> {summary['campaign_status_after']} "
        f"accounts_resumed={limits.get('resumed', 0)} accounts_active={active_count}/{len(accounts)} "
        f"activate_ok={activated.get('ok')} activate_http={activated.get('activate_status') or activated.get('patch_status')}"
    )
    try:
        from models import log_system_event

        log_system_event(
            source="instantly_ops",
            action="resume_sending",
            detail=(
                f"trigger={trigger} resumed={limits.get('resumed')} "
                f"campaign={summary['campaign_status_before']}->{summary['campaign_status_after']} "
                f"activate_ok={activated.get('ok')}"
            ),
            level="info",
        )
    except Exception:
        pass
    return summary


def pause_campaign(campaign_id: str | None = None) -> dict[str, Any]:
    """POST /campaigns/{id}/pause — stop campaign sending (for tests / manual ops)."""
    cid = _normalize_campaign_id(campaign_id)
    if not cid:
        return {"ok": False, "error": "missing_campaign_id"}
    camp_before = get_campaign(cid)
    status_before = _campaign_status_label(camp_before)
    status, body = instantly_request("POST", f"/campaigns/{cid}/pause", json_body={})
    camp_after = get_campaign(cid)
    return {
        "ok": status < 300,
        "pause_status": status,
        "status_before": status_before,
        "status_after": _campaign_status_label(camp_after),
        "body": body,
    }


def activate_campaign(campaign_id: str | None = None) -> dict[str, Any]:
    cid = _normalize_campaign_id(campaign_id)
    if not cid:
        return {"ok": False, "error": "missing_campaign_id"}
    camp_before = get_campaign(cid)
    status_before = _campaign_status_label(camp_before)
    status, body = instantly_request("POST", f"/campaigns/{cid}/activate", json_body={})
    if status < 300:
        camp_after = get_campaign(cid)
        return {
            "ok": True,
            "activate_status": status,
            "status_before": status_before,
            "status_after": _campaign_status_label(camp_after),
            "body": body,
        }
    attempts: list[dict[str, Any]] = [{"activate_status": status, "body": body}]
    for payload in ({"status": 1}, {"status": "active"}, {"is_active": True}):
        status, body = instantly_request("PATCH", f"/campaigns/{cid}", json_body=payload)
        attempts.append({"patch": payload, "status": status, "body": body})
        if status < 300:
            camp_after = get_campaign(cid)
            return {
                "ok": True,
                "patch_status": status,
                "status_before": status_before,
                "status_after": _campaign_status_label(camp_after),
                "body": body,
                "attempts": attempts,
            }
    camp_after = get_campaign(cid)
    return {
        "ok": False,
        "error": "campaign_activate_failed",
        "status_before": status_before,
        "status_after": _campaign_status_label(camp_after),
        "attempts": attempts,
    }


def instantly_status_snapshot(campaign_id: str | None = None) -> dict[str, Any]:
    """Human-readable campaign + inbox snapshot for logging and tests."""
    cid = _normalize_campaign_id(campaign_id)
    camp = get_campaign(cid) if cid else {}
    accounts = list_accounts()
    return {
        "campaign_id": cid,
        "campaign_status": _campaign_status_label(camp),
        "campaign_name": camp.get("name"),
        "campaign_raw_status": camp.get("status"),
        "accounts_total": len(accounts),
        "accounts_active": sum(1 for a in accounts if _account_is_active(a.get("status"))),
        "accounts": [
            {
                "email": a.get("email"),
                "status": a.get("status"),
                "daily_limit": a.get("daily_limit"),
            }
            for a in accounts
        ],
    }


def campaign_is_sending(campaign_id: str | None = None) -> bool:
    """Best-effort: campaign status looks active/running."""
    cid = _normalize_campaign_id(campaign_id)
    camp = get_campaign(cid) if cid else {}
    label = _campaign_status_label(camp).strip().lower()
    if label in {"1", "active", "running", "started", "live"}:
        return True
    if label in {"0", "2", "paused", "stopped", "inactive", "draft"}:
        return False
    if camp.get("is_active") is True:
        return True
    if camp.get("is_active") is False:
        return False
    return label != "unknown"


def campaign_status_report() -> dict[str, Any]:
    camp = get_campaign()
    accounts = list_accounts()
    active = sum(1 for a in accounts if _account_is_active(a.get("status")))
    low_limit = [
        a.get("email")
        for a in accounts
        if int(a.get("daily_limit") or 0) < int(os.getenv("INSTANTLY_PER_INBOX_DAILY_LIMIT", "30") or "30")
    ]
    return {
        "campaign": camp,
        "accounts_total": len(accounts),
        "accounts_active": active,
        "accounts_below_target_limit": low_limit,
    }


def sync_campaign_deliverability(campaign_id: str | None = None) -> dict[str, Any]:
    """Plain-text sending, no link tracking (better inbox placement). Open tracking optional."""
    cid = _normalize_campaign_id(campaign_id)
    if not cid:
        return {"ok": False, "error": "missing_campaign_id"}
    open_track = os.getenv("INSTANTLY_OPEN_TRACKING", "true").strip().lower() in {"1", "true", "yes"}
    patch = {
        "text_only": True,
        "first_email_text_only": True,
        "link_tracking": False,
        "open_tracking": open_track,
    }
    status, body = instantly_request("PATCH", f"/campaigns/{cid}", json_body=patch)
    return {"ok": status < 300, "patch_status": status, "patch": patch, "body": body}


def run_instantly_maintenance() -> dict[str, Any]:
    """Full sync: limits, resume, activate campaign, status snapshot."""
    from models import log_system_event

    probe = _api_probe()
    resume = resume_instantly_sending(trigger="maintenance")
    limits = resume.get("limits") or {}
    activated = resume.get("campaign_activate") or {}
    deliverability = sync_campaign_deliverability()
    status = campaign_status_report()
    summary = {
        "api_probe": probe,
        "limits": limits,
        "campaign_activate": activated,
        "campaign_deliverability": deliverability,
        "status": status,
    }
    try:
        log_system_event(
            source="instantly_ops",
            action="maintenance",
            detail=(
                f"accounts={limits.get('account_count')} updated={limits.get('updated')} "
                f"resumed={limits.get('resumed')} active_inboxes={status.get('accounts_active')}"
            ),
            level="info",
        )
    except Exception:
        pass
    return summary


if __name__ == "__main__":
    import json

    from dotenv import load_dotenv

    load_dotenv()
    print(json.dumps(run_instantly_maintenance(), indent=2, default=str))
