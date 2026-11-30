"""Corporate-standard UTC stdout logging helpers for the Agent service.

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
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AKIA***REDACTED***"),
    (
        re.compile(
            r"(\b(?:AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|PASSWORD|SECRET|API_KEY|ACCESS_TOKEN)\s*[=:]\s*)([^\s,;\"']+)",
            re.IGNORECASE,
        ),
        r"\1***",
    ),
)


def sanitize_log_message(text: str) -> str:
    """Redact accidental credentials or tokens before emitting a log line."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


class UtcFormatter(logging.Formatter):
    """UTC corporate formatter with automatic secret redaction."""

    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        return sanitize_log_message(super().format(record))
