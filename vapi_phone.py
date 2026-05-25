"""US E.164 formatting and Vapi outbound call placement (shared by server + cold_caller)."""
from __future__ import annotations

import os
import time
from typing import Any

import requests

VAPI_TRANSPORT_MARKERS = ("transport", "get transport", "call.start.error")


def normalize_us_e164(raw_phone: str | None) -> str | None:
    """
    Normalize to E.164 for US outbound (+1XXXXXXXXXX).
    Returns None if not a dialable US number.
    """
    if not raw_phone:
        return None
    digits = "".join(ch for ch in str(raw_phone) if ch.isdigit())
    if not digits:
        return None
    if len(digits) == 11 and digits.startswith("1"):
        national = digits[1:]
    elif len(digits) == 10:
        national = digits
    else:
        return None
    if national[0] in {"0", "1"}:
        return None
    if national[:3] == "555":
        return None
    return f"+1{national}"


def format_phone_for_speech(e164: str) -> str:
    """(210) 352-9032 style for spoken voicemail callback."""
    digits = "".join(ch for ch in e164 if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        return e164
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


def resolve_callback_phone_e164(api_key: str | None = None) -> str:
    """Telnyx BYO callback line (VAPI_PHONE_NUMBER_ID), else env override."""
    env = os.getenv("VAPI_CALLBACK_PHONE", "").strip()
    if env:
        normalized = normalize_us_e164(env)
        return normalized or env
    key = (api_key or os.getenv("VAPI_API_KEY", "")).strip()
    telnyx_id = os.getenv("VAPI_PHONE_NUMBER_ID", "").strip()
    for row in list_vapi_phone_numbers(key):
        if str(row.get("id") or "") == telnyx_id:
            num = str(row.get("number") or row.get("phoneNumber") or "").strip()
            if num:
                return normalize_us_e164(num) or num
        if str(row.get("provider") or "").lower() == "telnyx":
            num = str(row.get("number") or row.get("phoneNumber") or "").strip()
            if num:
                return normalize_us_e164(num) or num
    return "+12103529032"


def elliot_voicemail_message(api_key: str | None = None) -> str:
    spoken = format_phone_for_speech(resolve_callback_phone_e164(api_key))
    return (
        "Hey, this is Elliot calling from AutoYield Systems. "
        "I had a quick question about getting more customers for your business. "
        f"Give us a call back at {spoken} or check us out at autoyieldsystems.com. Talk soon."
    )


def elliot_voicemail_autodetect_instructions() -> str:
    from templates import ELLIOT_VOICEMAIL_AUTODETECT_INSTRUCTIONS

    return ELLIOT_VOICEMAIL_AUTODETECT_INSTRUCTIONS


def vapi_customer_name(owner_name: str | None, business_name: str | None, *, max_len: int = 40) -> str:
    """Vapi limits customer.name to 40 characters."""
    raw = (owner_name or business_name or "Prospect").strip()
    if len(raw) <= max_len:
        return raw
    return raw[: max_len - 3].rstrip() + "..."


def _response_implies_transport_failure(resp: requests.Response) -> bool:
    text = (resp.text or "").lower()
    return any(m in text for m in VAPI_TRANSPORT_MARKERS) or resp.status_code in {403, 502, 503}


def _ended_reason_implies_transport_failure(ended_reason: str | None) -> bool:
    er = (ended_reason or "").lower()
    return any(m in er for m in VAPI_TRANSPORT_MARKERS)


def _poll_call_start_transport_failure(call_id: str, api_key: str, *, max_wait: float = 22.0) -> bool:
    """True if the call ended quickly with Telnyx/BYO transport failure at start."""
    deadline = time.time() + max_wait
    while time.time() < deadline:
        try:
            resp = requests.get(
                f"https://api.vapi.ai/call/{call_id}",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=12,
            )
            if resp.status_code >= 300:
                return False
            data = resp.json() or {}
            er = str(data.get("endedReason") or "")
            status = str(data.get("status") or "").lower()
            if _ended_reason_implies_transport_failure(er):
                return True
            if status in {"in-progress", "ringing", "forwarding", "answered"}:
                return False
            if status == "ended" and er:
                return False
        except Exception:
            return False
        time.sleep(2)
    return False


def list_vapi_phone_numbers(api_key: str) -> list[dict[str, Any]]:
    if not api_key:
        return []
    try:
        resp = requests.get(
            "https://api.vapi.ai/phone-number",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=15,
        )
        if resp.status_code >= 300:
            return []
        rows = resp.json() or []
        return [r for r in rows if isinstance(r, dict)]
    except Exception:
        return []


def discover_vapi_managed_phone_number_id(api_key: str, *, exclude_id: str = "") -> str:
    """Vapi-hosted number (not BYO Telnyx) — avoids Call.start.error get transport."""
    preset = (
        os.getenv("VAPI_OUTBOUND_PHONE_NUMBER_ID", "").strip()
        or os.getenv("VAPI_FALLBACK_PHONE_NUMBER_ID", "").strip()
    )
    if preset and preset != exclude_id:
        return preset
    for row in list_vapi_phone_numbers(api_key):
        pid = str(row.get("id") or "")
        if not pid or pid == exclude_id:
            continue
        status = str(row.get("status") or "").lower()
        if status not in {"active", "connected", "ok", "1"}:
            continue
        if str(row.get("provider") or "").lower() == "vapi":
            return pid
    return ""


def discover_fallback_phone_number_id(api_key: str, *, exclude_id: str = "") -> str:
    """HTTP retry target when Telnyx BYO transport fails — Vapi-managed number."""
    return discover_vapi_managed_phone_number_id(api_key, exclude_id=exclude_id)


def resolve_outbound_phone_number_id(api_key: str | None = None) -> str:
    """
    Caller ID for outbound /call.
    Default: Telnyx BYO (VAPI_PHONE_NUMBER_ID). Fallback to Vapi-managed only on transport errors.
    """
    api_key = (api_key or os.getenv("VAPI_API_KEY", "")).strip()
    explicit = os.getenv("VAPI_OUTBOUND_PHONE_NUMBER_ID", "").strip()
    telnyx_id = os.getenv("VAPI_PHONE_NUMBER_ID", "").strip()
    if explicit:
        return explicit
    if telnyx_id:
        return telnyx_id
    prefer_vapi = os.getenv("VAPI_PREFER_VAPI_TRANSPORT", "false").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if prefer_vapi:
        managed = discover_vapi_managed_phone_number_id(api_key)
        if managed:
            return managed
    return ""


def build_vapi_call_payload(
    *,
    assistant_id: str,
    phone_number_id: str,
    e164: str,
    customer_name: str,
    first_message: str,
    purpose: str,
    correlation_id: str = "",
    business_name: str = "",
    system_prompt: str = "",
    extra_variables: dict[str, str] | None = None,
    hooks: list | None = None,
    credential_id: str = "",
    enable_ivr: bool = True,
    enable_voicemail: bool = True,
    api_key: str | None = None,
) -> dict[str, Any]:
    from templates import (
        ELLIOT_DTMF_TOOLS,
        ELLIOT_IVR_NAVIGATION_INSTRUCTIONS,
        ELLIOT_START_SPEAKING_PLAN_IVR,
        ELLIOT_VOICEMAIL_DETECTION,
    )

    prompt_text = (system_prompt or "").strip()
    if enable_ivr and ELLIOT_IVR_NAVIGATION_INSTRUCTIONS not in prompt_text:
        prompt_text = f"{prompt_text}\n\n{ELLIOT_IVR_NAVIGATION_INSTRUCTIONS}".strip()
    if enable_voicemail:
        vm_instr = elliot_voicemail_autodetect_instructions()
        if vm_instr not in prompt_text:
            prompt_text = f"{prompt_text}\n\n{vm_instr}".strip()
    variables = {
        "correlation_id": correlation_id,
        "purpose": purpose,
        "business_name": business_name,
        **(extra_variables or {}),
    }
    if prompt_text:
        variables["system_prompt"] = prompt_text
    overrides: dict[str, Any] = {
        "variableValues": variables,
        "firstMessage": first_message,
        "firstMessageMode": "assistant-speaks-first",
        "silenceTimeoutSeconds": 45,
        "maxDurationSeconds": 300,
    }
    if enable_ivr:
        # DTMF lives on the assistant model (see push_elliot_prompt_to_vapi.py). Partial model override breaks /call.
        overrides.update(ELLIOT_START_SPEAKING_PLAN_IVR)
    if enable_voicemail:
        overrides["voicemailMessage"] = elliot_voicemail_message(api_key)
        overrides["voicemailDetection"] = dict(ELLIOT_VOICEMAIL_DETECTION)
        # Idle hooks talk over VM greetings and block auto-play; Vapi handles VM via detection + message.
    elif hooks:
        overrides["hooks"] = hooks
    if credential_id:
        overrides["credentialIds"] = [credential_id]
    return {
        "assistantId": assistant_id,
        "phoneNumberId": phone_number_id,
        "customer": {"number": e164, "name": customer_name},
        "assistantOverrides": overrides,
    }


def place_vapi_outbound_call(
    *,
    e164: str,
    customer_name: str,
    first_message: str,
    purpose: str,
    correlation_id: str = "",
    business_name: str = "",
    system_prompt: str = "",
    extra_variables: dict[str, str] | None = None,
    hooks: list | None = None,
    api_key: str | None = None,
    assistant_id: str | None = None,
    phone_number_id: str | None = None,
    timeout: int = 25,
) -> tuple[bool, str, str | None]:
    """
    Place outbound call via Vapi API. Retries 429 and BYO transport failures with fallback number.
    """
    api_key = (api_key or os.getenv("VAPI_API_KEY", "")).strip()
    assistant_id = (assistant_id or os.getenv("VAPI_ASSISTANT_ID", "")).strip()
    phone_number_id = (phone_number_id or resolve_outbound_phone_number_id(api_key)).strip()
    telnyx_primary = os.getenv("VAPI_PHONE_NUMBER_ID", "").strip()
    credential_id = os.getenv("VAPI_OPENAI_CREDENTIAL_ID", "").strip()
    enable_fallback = os.getenv("VAPI_ENABLE_FALLBACK", "true").strip().lower() in {"1", "true", "yes", "on"}

    if not (api_key and assistant_id and phone_number_id and e164):
        return False, "missing_vapi_config_or_e164", None

    def _post(pid: str) -> requests.Response:
        payload = build_vapi_call_payload(
            assistant_id=assistant_id,
            phone_number_id=pid,
            e164=e164,
            customer_name=customer_name,
            first_message=first_message,
            purpose=purpose,
            correlation_id=correlation_id,
            business_name=business_name,
            system_prompt=system_prompt,
            extra_variables=extra_variables,
            hooks=hooks,
            credential_id=credential_id,
            api_key=api_key,
        )
        return requests.post(
            "https://api.vapi.ai/call",
            json=payload,
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=timeout,
        )

    chosen = phone_number_id
    resp = _post(chosen)
    if resp.status_code == 429:
        for wait in (2, 4):
            time.sleep(wait)
            resp = _post(chosen)
            if resp.status_code != 429:
                break

    if enable_fallback and resp.status_code >= 300 and _response_implies_transport_failure(resp):
        fallback = discover_fallback_phone_number_id(api_key, exclude_id=chosen)
        if fallback and fallback != chosen:
            retry = _post(fallback)
            if retry.status_code < 300:
                resp = retry
                chosen = fallback
            elif retry.status_code == 429:
                time.sleep(2)
                retry = _post(fallback)
                if retry.status_code < 300:
                    resp = retry
                    chosen = fallback

    if resp.status_code < 300:
        data = resp.json() if resp.content else {}
        call_id = data.get("id") or data.get("callId")
        if (
            enable_fallback
            and call_id
            and telnyx_primary
            and chosen == telnyx_primary
            and _poll_call_start_transport_failure(str(call_id), api_key)
        ):
            fallback = discover_fallback_phone_number_id(api_key, exclude_id=chosen)
            if fallback and fallback != chosen:
                retry = _post(fallback)
                if retry.status_code < 300:
                    data = retry.json() if retry.content else {}
                    call_id = data.get("id") or data.get("callId")
                    chosen = fallback
                elif retry.status_code == 429:
                    time.sleep(2)
                    retry = _post(fallback)
                    if retry.status_code < 300:
                        data = retry.json() if retry.content else {}
                        call_id = data.get("id") or data.get("callId")
                        chosen = fallback
        provider_hint = "vapi-managed" if chosen != telnyx_primary else "telnyx-byo"
        return True, f"placed:{chosen}:{provider_hint}", str(call_id) if call_id else None

    return False, f"vapi_{resp.status_code}:{(resp.text or '')[:240]}", None
