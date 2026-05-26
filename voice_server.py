"""
Voice bridge server — Telnyx Media Stream <-> OpenAI Realtime API.

Runs as a standalone FastAPI/uvicorn process alongside the Flask server.
Handles outbound cold calls (Elliot) and inbound callbacks on the Telnyx line.

    uvicorn voice_server:app --host 0.0.0.0 --port 8001
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import websockets
from dotenv import load_dotenv
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect

load_dotenv()

log = logging.getLogger("voice_server")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_REALTIME_MODEL = os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime-2")
OPENAI_VOICE = os.getenv("OPENAI_VOICE", "echo")
OPENAI_REALTIME_URL = f"wss://api.openai.com/v1/realtime?model={OPENAI_REALTIME_MODEL}"

TELNYX_API_KEY = os.getenv("TELNYX_API_KEY", "").strip()
TELNYX_CONNECTION_ID = os.getenv("TELNYX_CONNECTION_ID", "").strip()
TELNYX_PHONE_NUMBER = os.getenv("TELNYX_PHONE_NUMBER", "+12103529032").strip()

VOICE_SERVER_URL = os.getenv("VOICE_SERVER_URL", "").strip()

MAX_CALL_DURATION = int(os.getenv("MAX_CALL_DURATION_SECONDS", "600"))  # 10 min
SILENCE_TIMEOUT = float(os.getenv("VOICE_SILENCE_TIMEOUT", "4"))  # VM detection
NO_ANSWER_TIMEOUT = 30

VOICEMAIL_MESSAGE = (
    "Hey, this is Elliot from AutoYield Systems. "
    "I had a quick question about getting more customers for your business. "
    "Call us back at 210-352-9032 or check us out at autoyieldsystems.com. Talk soon."
)

PROMPT_FILE = Path(__file__).resolve().parent / "elliot_final_prompt.txt"


def _load_system_prompt() -> str:
    try:
        text = PROMPT_FILE.read_text(encoding="utf-8").strip()
        if text:
            return text
    except OSError:
        pass
    return (
        "You are Elliot, a confident sales rep from AutoYield Systems. "
        "Keep responses under 2 sentences. Be direct, warm, and natural."
    )


SYSTEM_PROMPT = _load_system_prompt()

app = FastAPI(title="AutoYield Voice Server")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ws_url(base: str, path: str) -> str:
    u = base.rstrip("/")
    if u.startswith("https://"):
        return "wss://" + u.removeprefix("https://") + path
    if u.startswith("http://"):
        return "ws://" + u.removeprefix("http://") + path
    return u + path


def _log_call(
    *,
    lead_id: int | None = None,
    business_name: str = "",
    phone: str = "",
    duration: int | None = None,
    transcript: str = "",
    outcome: str = "no_answer",
    call_control_id: str = "",
    direction: str = "outbound",
):
    try:
        from models import CustomCallLog, get_session

        with get_session() as session:
            existing = None
            if call_control_id:
                existing = (
                    session.query(CustomCallLog)
                    .filter(CustomCallLog.telnyx_call_control_id == call_control_id)
                    .first()
                )
            if existing:
                existing.outcome = outcome
                existing.call_duration_seconds = duration
                existing.transcript = transcript
                existing.ended_at = datetime.now(timezone.utc)
                session.add(existing)
            else:
                session.add(CustomCallLog(
                    lead_id=lead_id,
                    business_name=business_name,
                    phone=phone,
                    call_duration_seconds=duration,
                    transcript=transcript,
                    outcome=outcome,
                    telnyx_call_control_id=call_control_id,
                    direction=direction,
                ))
            session.commit()
    except Exception as exc:
        log.warning("Failed to log call: %s", exc)


async def _hangup_telnyx(call_control_id: str):
    """Send call hangup via Telnyx Call Control."""
    if not call_control_id:
        return
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                f"https://api.telnyx.com/v2/calls/{call_control_id}/actions/hangup",
                headers={"Authorization": f"Bearer {TELNYX_API_KEY}", "Content-Type": "application/json"},
                json={"command_id": f"hangup-{call_control_id[:8]}"},
            )
    except Exception as exc:
        log.warning("Hangup failed: %s", exc)


async def _send_dtmf_telnyx(call_control_id: str, digits: str):
    if not call_control_id:
        return
    import httpx
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                f"https://api.telnyx.com/v2/calls/{call_control_id}/actions/send_dtmf",
                headers={"Authorization": f"Bearer {TELNYX_API_KEY}", "Content-Type": "application/json"},
                json={"digits": digits, "duration_millis": 250},
            )
    except Exception as exc:
        log.warning("DTMF send failed: %s", exc)


# ---------------------------------------------------------------------------
# OpenAI Realtime session config
# ---------------------------------------------------------------------------

def _session_update_event(instructions: str) -> dict:
    return {
        "type": "session.update",
        "session": {
            "type": "realtime",
            "model": OPENAI_REALTIME_MODEL,
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    "format": {"type": "audio/pcmu"},
                    "turn_detection": {"type": "server_vad"},
                },
                "output": {
                    "format": {"type": "audio/pcmu"},
                    "voice": OPENAI_VOICE,
                },
            },
        },
    }


def _greet_event() -> dict:
    return {
        "type": "response.create",
        "response": {
            "output_modalities": ["audio"],
            "instructions": (
                "You just called this business. Say your opening line naturally: "
                "\"Hey, this is Elliot from AutoYield Systems — you got a quick second?\" "
                "Then stop and wait for their response."
            ),
        },
    }


def _voicemail_event() -> dict:
    return {
        "type": "response.create",
        "response": {
            "output_modalities": ["audio"],
            "instructions": (
                f"You reached voicemail. Say exactly this message, naturally: "
                f"\"{VOICEMAIL_MESSAGE}\" Then stop."
            ),
        },
    }


# ---------------------------------------------------------------------------
# Voicemail detection (transcript-based)
# ---------------------------------------------------------------------------

_VM_TRIGGERS = [
    "leave a message", "leave your name", "leave your message",
    "unavailable", "not available", "can't come to the phone",
    "sorry we missed your call", "after the tone", "after the beep",
    "record your message", "we'll return your call", "we will get back to you",
    "press pound when finished", "our office hours are",
]

_IVR_TRIGGERS = [
    "press 1", "press 2", "press 3", "press 4", "press 5",
    "press 6", "press 7", "press 8", "press 9", "press 0",
    "dial extension", "for sales", "for billing", "for the operator",
]


def _is_voicemail(text: str) -> bool:
    lower = text.lower()
    return any(trigger in lower for trigger in _VM_TRIGGERS)


def _is_ivr(text: str) -> bool:
    lower = text.lower()
    return any(trigger in lower for trigger in _IVR_TRIGGERS)


# ---------------------------------------------------------------------------
# WebSocket media bridge
# ---------------------------------------------------------------------------

@app.websocket("/media-stream")
async def media_stream(websocket: WebSocket):
    await websocket.accept()
    log.info("Telnyx media stream connected")

    call_control_id = ""
    lead_id: int | None = None
    business_name = ""
    phone = ""
    direction = "outbound"
    transcript_lines: list[str] = []
    call_start = time.time()
    last_audio_time = time.time()
    voicemail_sent = False
    greeted = False
    ivr_dtmf_sent = False
    outcome = "no_answer"

    try:
        async with websockets.connect(
            OPENAI_REALTIME_URL,
            additional_headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
        ) as openai_ws:
            await openai_ws.send(json.dumps(_session_update_event(SYSTEM_PROMPT)))
            session_ready = asyncio.Event()

            # --- Telnyx -> OpenAI ---
            async def telnyx_to_openai():
                nonlocal call_control_id, lead_id, business_name, phone, direction
                nonlocal last_audio_time, greeted
                try:
                    while True:
                        msg = await websocket.receive_text()
                        data = json.loads(msg)
                        event = data.get("event")

                        if event == "start":
                            meta = data.get("start") or data
                            call_control_id = str(meta.get("callControlId") or meta.get("call_control_id") or "")
                            custom = meta.get("customHeaders") or meta.get("custom_headers") or {}
                            lead_id_raw = custom.get("X-Lead-Id") or custom.get("x-lead-id")
                            lead_id = int(lead_id_raw) if lead_id_raw and lead_id_raw.strip() else None
                            business_name = custom.get("X-Business-Name") or custom.get("x-business-name") or ""
                            phone = str(meta.get("from") or meta.get("caller_id_number") or "")
                            if custom.get("X-Direction") == "inbound":
                                direction = "inbound"
                            log.info("Stream started: ccid=%s biz=%s phone=%s", call_control_id, business_name, phone)
                            await session_ready.wait()
                            if not greeted:
                                greeted = True
                                await openai_ws.send(json.dumps(_greet_event()))

                        elif event == "media":
                            payload = data.get("media", {}).get("payload", "")
                            if payload:
                                last_audio_time = time.time()
                                await openai_ws.send(json.dumps({
                                    "type": "input_audio_buffer.append",
                                    "audio": payload,
                                }))

                        elif event == "stop":
                            log.info("Telnyx stream stopped")
                            break

                        elif event == "dtmf":
                            log.info("DTMF received: %s", data.get("dtmf"))

                except WebSocketDisconnect:
                    log.info("Telnyx WebSocket disconnected")

            # --- OpenAI -> Telnyx ---
            async def openai_to_telnyx():
                nonlocal voicemail_sent, ivr_dtmf_sent, outcome
                try:
                    async for msg in openai_ws:
                        data = json.loads(msg)
                        etype = data.get("type", "")

                        if etype == "session.created":
                            log.info("OpenAI session created")

                        elif etype == "session.updated":
                            session_ready.set()
                            log.info("OpenAI session ready")

                        elif etype in ("response.output_audio.delta", "response.audio.delta"):
                            delta = data.get("delta", "")
                            if delta:
                                await websocket.send_text(json.dumps({
                                    "event": "media",
                                    "media": {"payload": delta},
                                }))

                        elif etype == "response.output_text.delta":
                            text = data.get("delta", "")
                            if text:
                                transcript_lines.append(f"elliot: {text}")

                        elif etype == "conversation.item.input_audio_transcription.completed":
                            text = data.get("transcript", "")
                            if text:
                                transcript_lines.append(f"caller: {text}")
                                if not voicemail_sent and _is_voicemail(text):
                                    log.info("Voicemail detected, sending VM message")
                                    voicemail_sent = True
                                    outcome = "voicemail"
                                    await openai_ws.send(json.dumps(_voicemail_event()))
                                    await asyncio.sleep(12)
                                    await _hangup_telnyx(call_control_id)
                                elif not ivr_dtmf_sent and _is_ivr(text):
                                    log.info("IVR detected, sending DTMF 1")
                                    ivr_dtmf_sent = True
                                    await _send_dtmf_telnyx(call_control_id, "1")
                                else:
                                    outcome = "answered"

                        elif etype == "error":
                            log.error("OpenAI error: %s", data)
                            break

                except Exception as exc:
                    log.warning("OpenAI listener error: %s", exc)

            # --- Watchdog: silence + max duration ---
            async def watchdog():
                nonlocal outcome, voicemail_sent
                while True:
                    await asyncio.sleep(1)
                    elapsed = time.time() - call_start
                    silence = time.time() - last_audio_time

                    if elapsed > MAX_CALL_DURATION:
                        log.info("Max call duration reached (%ds), hanging up", MAX_CALL_DURATION)
                        outcome = outcome if outcome != "no_answer" else "timeout"
                        await _hangup_telnyx(call_control_id)
                        break

                    if silence >= SILENCE_TIMEOUT and not voicemail_sent and elapsed > 6:
                        log.info("Silence detected (%.1fs), treating as voicemail", silence)
                        voicemail_sent = True
                        outcome = "voicemail"
                        await openai_ws.send(json.dumps(_voicemail_event()))
                        await asyncio.sleep(12)
                        await _hangup_telnyx(call_control_id)
                        break

            tasks = [
                asyncio.create_task(telnyx_to_openai()),
                asyncio.create_task(openai_to_telnyx()),
                asyncio.create_task(watchdog()),
            ]

            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    except Exception as exc:
        log.error("Voice bridge error: %s", exc)

    duration = int(time.time() - call_start)
    transcript = "\n".join(transcript_lines)
    log.info("Call ended: ccid=%s outcome=%s duration=%ds", call_control_id, outcome, duration)

    _log_call(
        lead_id=lead_id,
        business_name=business_name,
        phone=phone,
        duration=duration,
        transcript=transcript,
        outcome=outcome,
        call_control_id=call_control_id,
        direction=direction,
    )


# ---------------------------------------------------------------------------
# Telnyx webhooks (call status events)
# ---------------------------------------------------------------------------

@app.post("/webhooks/telnyx")
async def telnyx_webhook(request: Request):
    body = await request.json()
    event_type = (body.get("data") or {}).get("event_type", "")
    payload = (body.get("data") or {}).get("payload") or {}
    ccid = payload.get("call_control_id", "")

    log.info("Telnyx event: %s ccid=%s", event_type, ccid)

    if event_type == "call.hangup":
        log.info("Call hung up: %s reason=%s", ccid, payload.get("hangup_cause"))

    elif event_type == "call.initiated" and payload.get("direction") == "incoming":
        log.info("Inbound callback from %s", payload.get("from"))
        # Answer incoming call and start streaming
        if TELNYX_API_KEY and ccid:
            import httpx
            stream_url = _ws_url(VOICE_SERVER_URL, "/media-stream")
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    await client.post(
                        f"https://api.telnyx.com/v2/calls/{ccid}/actions/answer",
                        headers={"Authorization": f"Bearer {TELNYX_API_KEY}", "Content-Type": "application/json"},
                        json={
                            "stream_url": stream_url,
                            "stream_track": "inbound_track",
                            "stream_codec": "PCMU",
                            "stream_bidirectional_mode": "rtp",
                            "stream_bidirectional_codec": "PCMU",
                            "stream_bidirectional_sampling_rate": 8000,
                            "send_silence_when_idle": True,
                            "custom_headers": {"X-Direction": "inbound"},
                        },
                    )
                    log.info("Answered inbound call %s", ccid)
            except Exception as exc:
                log.error("Failed to answer inbound call: %s", exc)

    return {"received": True}


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@app.get("/")
async def health():
    return {"status": "ok", "service": "voice_server", "model": OPENAI_REALTIME_MODEL}


@app.get("/health")
async def health_check():
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Mount Flask (all existing routes) as fallback under the same ASGI server.
# FastAPI routes (/media-stream, /webhooks/telnyx, /health) take priority;
# everything else falls through to Flask.
# ---------------------------------------------------------------------------

try:
    from a2wsgi import WSGIMiddleware
    from server import app as flask_app  # noqa: E402

    app.mount("/", WSGIMiddleware(flask_app))
    log.info("Flask app mounted under ASGI voice server")
except Exception as _mount_exc:
    log.warning("Could not mount Flask app: %s (voice-only mode)", _mount_exc)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", os.getenv("VOICE_SERVER_PORT", "8001")))
    uvicorn.run("voice_server:app", host="0.0.0.0", port=port, log_level="info")
