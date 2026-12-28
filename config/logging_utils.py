"""UTC stdout logging helpers for the Agent service.

Used by ``config/logging.json`` (loaded via Uvicorn ``--log-config``). Keeps all
container logs strictly on stdout (Spec 8.1) with:
  - ISO-8601 UTC millisecond timestamps (``YYYY-MM-DDTHH:MM:SS.mmmZ``)
  - Fixed-width severity, service, and component columns
  - Defensive redaction of database credentials, AWS access keys, and tokens
"""
from __future__ import annotations

import logging
import re
import time

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(postgres(?:ql)?://[^:\s/@]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"(redis://[^:\s/@]*:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"(imaps?://[^:\s/]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AKIA***REDACTED***"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (
        re.compile(
            r"(\b(?:AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|LAKERA_GUARD_API_KEY|LANGFUSE_SECRET_KEY|GRAFANA_ADMIN_PASSWORD|GF_SECURITY_ADMIN_PASSWORD|IMAP_PASSWORD|IMAP_APP_PASSWORD|EMAIL_WEBHOOK_SECRET|A2A_SERVICE_SECRET|PASSWORD|SECRET|API_KEY|ACCESS_TOKEN)\s*[=:]\s*)([^\s,;\"']+)",
            re.IGNORECASE,
        ),
        r"\1***",
    ),
    (re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/-]+=*)", re.IGNORECASE), r"\1***"),
    (re.compile(r"\b(?:sk-lf-[A-Za-z0-9_-]{12,}|sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{30,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"), "[REDACTED_TOKEN]"),
)


def sanitize_log_message(text: str) -> str:
    """Redact accidental credentials or tokens before emitting a log line."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


def append_correlation_context(text: str) -> str:
    """Append active ``invoice_id``, ``request_id``, and ``trace_id`` fields if not already present."""
    try:
        from a2a_servers.common.telemetry import _CORRELATION_VAR

        corr = _CORRELATION_VAR.get()
    except Exception:  # noqa: BLE001
        return text
    if corr is None:
        return text
    extras: list[str] = []
    if corr.invoice_id and "invoice_id=" not in text:
        extras.append(f"invoice_id={corr.invoice_id}")
    if corr.request_id and "request_id=" not in text:
        extras.append(f"request_id={corr.request_id}")
    if corr.trace_id and "trace_id=" not in text:
        extras.append(f"trace_id={corr.trace_id}")
    if not extras:
        return text
    if "\n" in text:
        first, rest = text.split("\n", 1)
        return f"{first} {' '.join(extras)}\n{rest}"
    return f"{text} {' '.join(extras)}"


class UtcFormatter(logging.Formatter):
    """UTC log formatter with automatic correlation IDs and secret redaction."""

    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        """Format ``record`` with a UTC timestamp, active correlation IDs, and secret redaction."""
        formatted = super().format(record)
        return sanitize_log_message(append_correlation_context(formatted))
