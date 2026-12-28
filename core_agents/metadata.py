"""E-mail metadata (.json) that arrives together with invoice attachments.

    {"sender": "...", "subject": "Rechnung RE-2025-004 - Bestellung PO-1004",
     "received_timestamp": "...", "language": "de", "attachments": ["INV_DE_004.docx"]}

The monitor moves every valid metadata file from incoming/ to metadata/.
When an invoice is processed, the metadata that lists its file name in
`attachments` is attached to it. Metadata is optional: invoices without it
are processed normally.

What it is used for:
  * language hint (when text-based detection is unsure)
  * PO number fallback (regex on the subject, e.g. "Bestellung PO-1004")
  * sender / subject / received time stored in the audit trail
"""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from pydantic import ValidationError

from config.config import get_settings
from core_agents.domain import EmailMetadata

log = logging.getLogger(__name__)

PO_RE = re.compile(r"\bPO[-\s]?\d{3,}\b", re.IGNORECASE)


def read_metadata_file(path: Path) -> EmailMetadata | None:
    """Parse a metadata JSON. Returns None if it is not valid metadata."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return None
        meta = EmailMetadata.model_validate(data)
    except (OSError, ValueError, ValidationError):
        return None
    return meta if meta.attachments else None


def find_metadata_for(file_name: str) -> EmailMetadata | None:
    """Newest metadata file in METADATA_DIR whose attachments include file_name
    (case-insensitive)."""
    target = file_name.lower()
    directory = get_settings().METADATA_DIR
    if not directory.exists():
        return None
    candidates = sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        meta = read_metadata_file(path)
        if meta and target in {Path(a).name.lower() for a in meta.attachments}:
            return meta
    return None


def po_from_text(*texts: str | None) -> str | None:
    """First PO-like token in the given texts, normalised to 'PO-1004'."""
    for text in texts:
        if not text:
            continue
        m = PO_RE.search(text)
        if m:
            digits = re.sub(r"\D", "", m.group(0))
            return f"PO-{digits}"
    return None


def as_state(meta: EmailMetadata | None) -> dict | None:
    """Serialize EmailMetadata into a JSON-compatible dict for LangGraph state, or return None."""
    return json.loads(meta.model_dump_json()) if meta else None
