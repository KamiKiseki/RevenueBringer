"""Poll Mailforge / SMTP inbox via IMAP for campaign email replies."""
from __future__ import annotations

import email
import imaplib
import os
import re
from email.header import decode_header
from email.utils import parseaddr
from typing import Any

from inbound_reply_handler import process_inbound_reply


def _env_bool(name: str, default: bool = True) -> bool:
    return os.getenv(name, "true" if default else "false").strip().lower() in {"1", "true", "yes", "on"}


def _smtp_user() -> str:
    return (os.getenv("SMTP_USER") or os.getenv("SMTP_USERNAME") or "").strip()


def _imap_host() -> str:
    return (os.getenv("IMAP_HOST") or os.getenv("SMTP_HOST") or "").strip()


def _imap_port() -> int:
    raw = (os.getenv("IMAP_PORT") or "").strip()
    if raw.isdigit():
        return int(raw)
    smtp_port = int(os.getenv("SMTP_PORT", "587") or "587")
    return 993 if smtp_port in {465, 993} else 993


def _our_addresses() -> set[str]:
    addrs: set[str] = set()
    for key in ("SMTP_USER", "SMTP_USERNAME", "SMTP_FROM_EMAIL", "REPLY_TO_EMAIL"):
        val = os.getenv(key, "").strip().lower()
        if val and "@" in val:
            addrs.add(val)
    return addrs


def _decode_header_value(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, enc in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(enc or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_body(msg: email.message.Message) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and part.get_content_disposition() != "attachment":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    return payload.decode(charset, errors="replace").strip()
        for part in msg.walk():
            if part.get_content_type() == "text/html" and part.get_content_disposition() != "attachment":
                payload = part.get_payload(decode=True)
                if payload:
                    charset = part.get_content_charset() or "utf-8"
                    text = payload.decode(charset, errors="replace")
                    return re.sub(r"<[^>]+>", " ", text).strip()
    payload = msg.get_payload(decode=True)
    if isinstance(payload, bytes):
        return payload.decode(msg.get_content_charset() or "utf-8", errors="replace").strip()
    return str(payload or "").strip()


def _is_automated(msg: email.message.Message, from_addr: str) -> bool:
    lower_from = from_addr.lower()
    if any(x in lower_from for x in ("mailer-daemon", "noreply", "no-reply", "donotreply", "postmaster")):
        return True
    auto = (msg.get("Auto-Submitted") or "").lower()
    if auto and auto != "no":
        return True
    precedence = (msg.get("Precedence") or "").lower()
    if precedence in {"bulk", "junk", "list", "auto_reply"}:
        return True
    return False


def _looks_like_reply(msg: email.message.Message) -> bool:
    if msg.get("In-Reply-To") or msg.get("References"):
        return True
    subject = _decode_header_value(msg.get("Subject"))
    return bool(re.match(r"^re:\s", subject, re.I))


def _connect_imap() -> imaplib.IMAP4_SSL:
    host = _imap_host()
    user = _smtp_user()
    password = (os.getenv("SMTP_PASSWORD") or "").strip()
    if not host or not user or not password:
        raise RuntimeError("missing_imap_credentials (SMTP_HOST/IMAP_HOST, SMTP_USER, SMTP_PASSWORD)")
    port = _imap_port()
    print(f"[ops] Reply checker: connecting IMAP {host}:{port} as {user}")
    client = imaplib.IMAP4_SSL(host, port)
    client.login(user, password)
    return client


def check_mail_replies(*, mailbox: str = "INBOX", mark_seen: bool = True) -> dict[str, Any]:
    """
    Fetch UNSEEN messages; process replies from prospects (not our own inboxes).
    """
    if not _env_bool("REPLY_CHECKER_ENABLED", True):
        return {"ok": True, "skipped": "disabled"}

    our_addrs = _our_addresses()
    summary: dict[str, Any] = {
        "ok": True,
        "scanned": 0,
        "processed": 0,
        "skipped": [],
        "results": [],
    }

    client = _connect_imap()
    try:
        client.select(mailbox)
        typ, data = client.search(None, "UNSEEN")
        if typ != "OK" or not data or not data[0]:
            return summary

        for num in data[0].split():
            summary["scanned"] += 1
            typ, fetched = client.fetch(num, "(RFC822)")
            if typ != "OK" or not fetched or not fetched[0]:
                continue
            raw = fetched[0][1]
            if not isinstance(raw, (bytes, bytearray)):
                continue
            msg = email.message_from_bytes(raw)
            from_addr = parseaddr(_decode_header_value(msg.get("From")))[1].strip().lower()
            if not from_addr:
                summary["skipped"].append({"reason": "no_from"})
                continue
            if from_addr in our_addrs:
                summary["skipped"].append({"reason": "own_inbox", "from": from_addr})
                if mark_seen:
                    client.store(num, "+FLAGS", "\\Seen")
                continue
            if _is_automated(msg, from_addr):
                summary["skipped"].append({"reason": "automated", "from": from_addr})
                if mark_seen:
                    client.store(num, "+FLAGS", "\\Seen")
                continue
            if not _looks_like_reply(msg):
                summary["skipped"].append({"reason": "not_a_reply", "from": from_addr})
                continue

            message_id = (msg.get("Message-ID") or "").strip() or None
            body = _extract_body(msg)
            result = process_inbound_reply(
                email=from_addr,
                body=body,
                provider_message_id=message_id,
                channel="email",
                source="imap",
            )
            summary["results"].append({"from": from_addr, **result})
            if result.get("ok") and not result.get("skipped"):
                summary["processed"] += 1
            if mark_seen:
                client.store(num, "+FLAGS", "\\Seen")
    finally:
        try:
            client.logout()
        except Exception:
            pass

    return summary


if __name__ == "__main__":
    import json
    from dotenv import load_dotenv

    load_dotenv()
    print(json.dumps(check_mail_replies(), indent=2, default=str))
