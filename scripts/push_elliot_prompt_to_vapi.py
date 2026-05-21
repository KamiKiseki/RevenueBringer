"""
Push elliot_final_prompt.txt to the Vapi assistant (system prompt, DTMF, IVR, voicemail).

Requires .env: VAPI_API_KEY, VAPI_ASSISTANT_ID
Usage: python scripts/push_elliot_prompt_to_vapi.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from templates import (
    ELLIOT_DTMF_TOOLS,
    ELLIOT_IVR_NAVIGATION_INSTRUCTIONS,
    ELLIOT_START_SPEAKING_PLAN_IVR,
    ELLIOT_VAPI_IDLE_HOOKS,
    ELLIOT_VOICEMAIL_DETECTION,
)
from vapi_phone import elliot_voicemail_instructions, elliot_voicemail_message

PROMPT_FILE = ROOT / "elliot_final_prompt.txt"


def _merge_dtmf_tools(existing: list) -> list:
    tools = list(existing or [])
    if not any(isinstance(t, dict) and t.get("type") == "dtmf" for t in tools):
        tools.extend(ELLIOT_DTMF_TOOLS)
    return tools


def main() -> int:
    load_dotenv(ROOT / ".env")
    key = os.getenv("VAPI_API_KEY", "").strip()
    aid = os.getenv("VAPI_ASSISTANT_ID", "").strip()
    if not key or not aid:
        print("ERROR: Set VAPI_API_KEY and VAPI_ASSISTANT_ID in .env", file=sys.stderr)
        return 1
    if not PROMPT_FILE.is_file():
        print(f"ERROR: Missing {PROMPT_FILE}", file=sys.stderr)
        return 1
    prompt = PROMPT_FILE.read_text(encoding="utf-8").strip()
    if not prompt:
        print("ERROR: Prompt file is empty", file=sys.stderr)
        return 1
    if ELLIOT_IVR_NAVIGATION_INSTRUCTIONS not in prompt:
        prompt = f"{prompt}\n\n{ELLIOT_IVR_NAVIGATION_INSTRUCTIONS}"
    vm_block = elliot_voicemail_instructions(key)
    if vm_block not in prompt:
        prompt = f"{prompt}\n\n{vm_block}"

    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    base = f"https://api.vapi.ai/assistant/{aid}"

    r = requests.get(base, headers={"Authorization": f"Bearer {key}"}, timeout=45)
    if r.status_code >= 300:
        print(f"GET assistant failed: {r.status_code} {r.text[:400]}", file=sys.stderr)
        return 1

    body = r.json()
    model = dict(body.get("model") or {})
    msgs: list = list(model.get("messages") or [])
    replaced = False
    for i, msg in enumerate(msgs):
        if (msg or {}).get("role") == "system":
            msgs[i] = {"role": "system", "content": prompt}
            replaced = True
            break
    if not replaced:
        msgs.insert(0, {"role": "system", "content": prompt})
    model["messages"] = msgs
    model["tools"] = _merge_dtmf_tools(model.get("tools"))

    patch_body = {
        "model": model,
        "hooks": ELLIOT_VAPI_IDLE_HOOKS,
        "voicemailMessage": elliot_voicemail_message(key),
        "voicemailDetection": dict(ELLIOT_VOICEMAIL_DETECTION),
        **ELLIOT_START_SPEAKING_PLAN_IVR,
    }

    patch = requests.patch(base, headers=headers, json=patch_body, timeout=60)
    if patch.status_code >= 300:
        print(f"PATCH failed: {patch.status_code} {patch.text[:600]}", file=sys.stderr)
        return 1

    print(
        f"OK: Updated Vapi assistant {aid}\n"
        f"  - system prompt from {PROMPT_FILE.name}\n"
        f"  - DTMF tool (model.tools)\n"
        f"  - voicemailDetection provider=vapi\n"
        f"  - voicemailMessage: {elliot_voicemail_message(key)[:80]}...\n"
        f"  - IVR smartEndpointing\n"
        f"  - idle hooks ({len(ELLIOT_VAPI_IDLE_HOOKS)})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
