"""Company-domain Inbound Webhook Email Adapter (SendGrid, Mailgun, AWS SES/SNS, Postmark, Generic JSON).

Converts verified HTTP webhook payloads directly into ``NormalizedEmail`` so migrating
from IMAP polling to a production company domain (e.g. ``invoices@company.com``) requires
ZERO changes to core email ingestion, qualification, PDF rendering, or downstream workflows.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import uuid
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from integrations.email_providers.schemas import (
    AttachmentDisposition,
    EmailProviderType,
    NormalizedAttachment,
    NormalizedEmail,
)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]")

_MIME_TO_EXT: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "image/png": ".png",
    "text/plain": ".txt",
}


def sanitize_attachment_filename(raw_name: str | None, *, fallback_stem: str, mime_type: str) -> str:
    """Strip directory traversal (POSIX/Windows), null bytes, and unsafe characters."""
    cleaned = (raw_name or "").replace("\x00", "").strip()
    if cleaned:
        # Handle both POSIX and Windows separators regardless of host OS
        cleaned = PureWindowsPath(cleaned).name
        cleaned = PurePosixPath(cleaned).name
        cleaned = _SAFE_NAME_RE.sub("_", cleaned).strip(" .")
    if not cleaned:
        ext = _MIME_TO_EXT.get(mime_type.lower(), ".bin")
        cleaned = f"{fallback_stem}{ext}"
    p = Path(cleaned)
    stem = (p.stem or fallback_stem)[:160]
    ext = p.suffix.lower()[:16]
    if not ext:
        ext = _MIME_TO_EXT.get(mime_type.lower(), "")
    return f"{stem}{ext}"


def sniff_mime_and_ext(content: bytes, declared_mime: str, filename: str) -> tuple[str, str]:
    """Sniff magic bytes when MIME is generic (application/octet-stream) or extension is missing."""
    mime = (declared_mime or "application/octet-stream").split(";", 1)[0].strip().lower()
    ext = Path(filename).suffix.lower()

    if content.startswith(b"%PDF-"):
        mime = "application/pdf"
        if ext != ".pdf":
            filename = f"{Path(filename).stem}.pdf"
    elif content.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
        if ext != ".png":
            filename = f"{Path(filename).stem}.png"
    elif content.startswith(b"PK\x03\x04") and (b"word/document.xml" in content[:65536] or ext == ".docx"):
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        if ext != ".docx":
            filename = f"{Path(filename).stem}.docx"
    elif mime == "text/plain" and not ext:
        filename = f"{Path(filename).stem}.txt"

    return mime, filename


def verify_webhook_signature(
    *,
    raw_body: bytes,
    signature_header: str | None,
    secret: str,
) -> bool:
    """Constant-time HMAC-SHA256 verification (supports plain hex or 'sha256=<hex>')."""
    if not secret or not signature_header:
        return False
    provided = signature_header.strip()
    if provided.lower().startswith("sha256="):
        provided = provided.split("=", 1)[1].strip()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(provided.lower(), expected.lower())


def _parse_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 string, RFC 2822 date, or datetime object into a UTC-aware datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
    raw = str(value).strip()
    if not raw:
        return None
    # Try ISO-8601 first, then fall back to RFC 2822 email Date headers
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    except (TypeError, ValueError):
        return None


class WebhookEmailAdapter:
    """Normalizes inbound webhook JSON payloads from any mail gateway into ``NormalizedEmail``."""

    provider_name = "webhook"

    @staticmethod
    def parse_json_payload(
        provider: str,
        payload: dict[str, Any],
        *,
        max_attachment_bytes: int = 50 * 1024 * 1024,
    ) -> NormalizedEmail:
        """Convert a gateway webhook JSON dict into an immutable NormalizedEmail.

        Normalizes envelope fields (sender, recipients, subject, bodies), decodes raw or
        base64-encoded attachments with magic-byte MIME sniffing, and retains a safe subset
        of headers used for auto-reply detection.
        """
        clean_provider = re.sub(r"[^a-z0-9_-]", "", (provider or "generic").lower()) or "generic"
        event_id = str(
            payload.get("event_id")
            or payload.get("id")
            or payload.get("message_id")
            or uuid.uuid4().hex
        ).strip()
        account_id = str(payload.get("account_id") or f"webhook-{clean_provider}")

        raw_mid = payload.get("message_id") or (payload.get("headers") or {}).get("Message-ID")
        message_id = str(raw_mid).strip() if raw_mid else None

        # Normalize sender, recipients, subject, and text/HTML body fields
        sender = str(payload.get("sender") or payload.get("from") or "").strip() or None
        raw_recip = payload.get("recipients") or payload.get("to") or ()
        if isinstance(raw_recip, str):
            recipients = tuple(r.strip() for r in raw_recip.split(",") if r.strip())
        elif isinstance(raw_recip, (list, tuple)):
            recipients = tuple(str(r).strip() for r in raw_recip if str(r).strip())
        else:
            recipients = ()

        subject_raw = payload.get("subject")
        subject = str(subject_raw).strip() if subject_raw is not None and str(subject_raw).strip() else None
        body_text_raw = payload.get("body_text") or payload.get("text")
        body_text = str(body_text_raw).strip() if body_text_raw and str(body_text_raw).strip() else None
        body_html_raw = payload.get("body_html") or payload.get("html")
        body_html = str(body_html_raw).strip() if body_html_raw and str(body_html_raw).strip() else None

        # Decode attachments from raw bytes or base64, sanitize filenames, and sniff MIME types
        attachments: list[NormalizedAttachment] = []
        for idx, raw_att in enumerate(payload.get("attachments") or (), start=1):
            if not isinstance(raw_att, dict):
                continue
            raw_bytes: bytes
            if isinstance(raw_att.get("content_bytes"), (bytes, bytearray)):
                raw_bytes = bytes(raw_att["content_bytes"])
            elif isinstance(raw_att.get("content_base64"), str):
                raw_bytes = base64.b64decode(raw_att["content_base64"], validate=False)
            elif isinstance(raw_att.get("content"), str):
                raw_bytes = base64.b64decode(raw_att["content"], validate=False)
            else:
                continue
            if len(raw_bytes) > max_attachment_bytes:
                # Preserve attachment metadata with oversized size_bytes so qualifier logs explicit discard
                pass
            declared_mime = str(raw_att.get("mime_type") or raw_att.get("content_type") or "application/octet-stream")
            orig_name = raw_att.get("filename") or raw_att.get("name")
            safe_name = sanitize_attachment_filename(
                str(orig_name) if orig_name else None,
                fallback_stem=f"webhook_{event_id[:12]}_att_{idx:02d}",
                mime_type=declared_mime,
            )
            sniffed_mime, safe_name = sniff_mime_and_ext(raw_bytes, declared_mime, safe_name)
            disp_raw = str(raw_att.get("content_disposition") or raw_att.get("disposition") or "").lower()
            if "inline" in disp_raw:
                disp = AttachmentDisposition.INLINE
            elif "attachment" in disp_raw:
                disp = AttachmentDisposition.ATTACHMENT
            else:
                disp = AttachmentDisposition.UNKNOWN
            cid_raw = raw_att.get("content_id")
            cid = str(cid_raw).strip("<> ") if cid_raw else None
            attachments.append(
                NormalizedAttachment(
                    filename=safe_name,
                    original_filename=str(orig_name) if orig_name else None,
                    mime_type=sniffed_mime,
                    content=raw_bytes,
                    size_bytes=len(raw_bytes),
                    content_disposition=disp,
                    content_id=cid or None,
                )
            )

        # Retain only headers needed by downstream auto-reply and threading checks
        raw_headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        safe_headers = {
            str(k).lower(): str(v).strip()
            for k, v in raw_headers.items()
            if str(k).lower() in ("auto-submitted", "x-autoreply", "precedence", "content-type", "in-reply-to")
            and v is not None
        }

        return NormalizedEmail(
            provider=EmailProviderType.WEBHOOK,
            account_id=account_id,
            source_id=f"webhook:{clean_provider}:{event_id}",
            message_id=message_id,
            uid=None,
            folder=clean_provider,
            sender=sender,
            recipients=recipients,
            subject=subject,
            received_at=_parse_timestamp(payload.get("received_at") or payload.get("date")),
            body_text=body_text,
            body_html=body_html,
            attachments=tuple(attachments),
            headers=safe_headers,
        )
