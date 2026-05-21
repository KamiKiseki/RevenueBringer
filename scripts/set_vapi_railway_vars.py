#!/usr/bin/env python3
"""Set VAPI fallback env vars on Railway via GraphQL (uses ~/.railway/config.json token)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
CONFIG = Path.home() / ".railway" / "config.json"
GRAPHQL = "https://backboard.railway.com/graphql/v2"

MUTATION = """
mutation variableCollectionUpsert($input: VariableCollectionUpsertInput!) {
  variableCollectionUpsert(input: $input)
}
"""

VARS = {
    "VAPI_ENABLE_FALLBACK": "true",
    "VAPI_PREFER_VAPI_TRANSPORT": "true",
    "VAPI_OUTBOUND_PHONE_NUMBER_ID": "3a4b6640-55f5-413b-b094-12ce83674f16",
    "VAPI_FALLBACK_PHONE_NUMBER_ID": "3a4b6640-55f5-413b-b094-12ce83674f16",
}


def _railway_auth() -> str:
    if not CONFIG.exists():
        raise SystemExit(f"Missing {CONFIG} — run: railway login")
    data = json.loads(CONFIG.read_text(encoding="utf-8"))
    token = (data.get("user") or {}).get("accessToken") or ""
    if not token:
        raise SystemExit("No Railway accessToken in config — run: railway login")
    return token


def _project_context() -> dict[str, str]:
    data = json.loads(CONFIG.read_text(encoding="utf-8"))
    projects = data.get("projects") or {}
    entry = projects.get(str(ROOT)) or next(iter(projects.values()), None)
    if not entry:
        raise SystemExit("No linked Railway project for this repo — run: railway link")
    return {
        "projectId": entry["project"],
        "environmentId": entry["environment"],
        "serviceId": entry["service"],
    }


def main() -> int:
    ctx = _project_context()
    token = _railway_auth()
    payload = {
        "query": MUTATION,
        "variables": {
            "input": {
                **ctx,
                "variables": VARS,
                "replace": False,
            }
        },
    }
    resp = requests.post(
        GRAPHQL,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json=payload,
        timeout=30,
    )
    body = resp.json() if resp.content else {}
    if resp.status_code >= 300 or body.get("errors"):
        print(json.dumps(body, indent=2))
        return 1
    print("OK: set on Railway (RevenueBringer / production):")
    for k, v in VARS.items():
        print(f"  {k}={v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
