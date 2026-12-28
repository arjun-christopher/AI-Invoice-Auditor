"""UTC stdout logger for the Streamlit UI service.

Writes strictly to stdout (Spec 8.1) and is idempotent across Streamlit script
reruns so handlers are never duplicated.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time

_PARENT_NAME = "streamlit_ui"

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(postgres(?:ql)?://[^:\s/@]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"(redis://[^:\s/@]*:)([^@\s]+)(@)", re.IGNORECASE), r"\1***\3"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "AKIA***REDACTED***"),
    (
        re.compile(
            r"(\b(?:AWS_SECRET_ACCESS_KEY|AWS_SESSION_TOKEN|LAKERA_GUARD_API_KEY|PASSWORD|SECRET|API_KEY|ACCESS_TOKEN)\s*[=:]\s*)([^\s,;\"']+)",
            re.IGNORECASE,
        ),
        r"\1***",
    ),
    (re.compile(r"(\bBearer\s+)([A-Za-z0-9._~+/-]+=*)", re.IGNORECASE), r"\1***"),
)


def sanitize_log_message(text: str) -> str:
    """Redact credentials, tokens, and API keys matching ``_SECRET_PATTERNS`` from log text."""
    cleaned = text
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    return cleaned


class _UtcFormatter(logging.Formatter):
    """Log formatter that emits UTC timestamps and redacts secrets before output."""

    converter = time.gmtime

    def format(self, record: logging.LogRecord) -> str:
        """Format ``record`` with UTC timestamps and scrub secret patterns from the result."""
        return sanitize_log_message(super().format(record))


def _ensure_parent() -> logging.Logger:
    """Configure the shared ``streamlit_ui`` stdout logger once and quiet noisy HTTP clients."""
    parent = logging.getLogger(_PARENT_NAME)
    level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    parent.setLevel(level)
    if not parent.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            _UtcFormatter(
                fmt="%(asctime)s.%(msecs)03dZ | %(levelname)-7s | streamlit    | %(name)-25s | %(message)s",
                datefmt="%Y-%m-%dT%H:%M:%S",
            )
        )
        parent.addHandler(handler)
        parent.propagate = False
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return parent


def get_logger(component: str) -> logging.Logger:
    """Return a child logger under ``streamlit_ui.<component>``."""
    _ensure_parent()
    clean = component.strip().lstrip(".")
    return logging.getLogger(f"{_PARENT_NAME}.{clean}" if clean else _PARENT_NAME)
