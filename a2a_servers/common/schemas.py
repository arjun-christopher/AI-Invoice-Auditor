"""Strict Pydantic v2 wire contracts for all A2A DataPart requests and responses.

Every request DTO uses ``extra='forbid'`` and enforces size, binary-blob, and
path-confinement invariants (see docs/features/a2a_protocol.md).
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from a2a.types import Message, Part
from google.protobuf import json_format, struct_pb2
from pydantic import BaseModel, ConfigDict, Field, field_validator

from core_agents.domain import HumanDecision
from config.config import get_settings
from mcp_servers.common.schemas import ToolValidationError, ensure_confined_path

_BASE64_DATA_URI_RE = re.compile(r"^data:[^;]+;base64,", re.IGNORECASE)
_DISALLOWED_BINARY_KEYS = frozenset({"file_bytes", "pdf_bytes", "image_bytes", "base64", "binary_content", "raw_pdf"})


def _reject_binary_blobs(obj: Any, *, _depth: int = 0) -> None:
    """Reject raw base64/binary file payloads over A2A JSON (files stay on volumes)."""
    if _depth > 16:
        raise ValueError("payload nesting depth exceeds limit")
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in _DISALLOWED_BINARY_KEYS:
                raise ValueError(f"binary payload key {k!r} is forbidden over A2A; pass file_path reference only")
            _reject_binary_blobs(v, _depth=_depth + 1)
    elif isinstance(obj, list):
        for item in obj:
            _reject_binary_blobs(item, _depth=_depth + 1)
    elif isinstance(obj, str):
        if _BASE64_DATA_URI_RE.match(obj):
            raise ValueError("base64 data URIs are forbidden over A2A; pass file_path reference only")


# ---------------------------------------------------------------------------
# Protobuf Part <-> Python dict / text helpers
# ---------------------------------------------------------------------------
def make_data_part(data: dict[str, Any], *, metadata: dict[str, Any] | None = None) -> Part:
    """Encode a JSON-serializable dict into an A2A v1.0 protobuf ``Part(data=...)``."""
    clean = json.loads(json.dumps(data, default=str))
    val = struct_pb2.Value()
    json_format.ParseDict(clean, val)
    kw: dict[str, Any] = {"data": val, "media_type": "application/json"}
    if metadata:
        meta_struct = struct_pb2.Struct()
        json_format.ParseDict(json.loads(json.dumps(metadata, default=str)), meta_struct)
        kw["metadata"] = meta_struct
    return Part(**kw)


def make_text_part(text: str, *, metadata: dict[str, Any] | None = None) -> Part:
    """Encode a UTF-8 string into an A2A v1.0 protobuf ``Part(text=...)``."""
    kw: dict[str, Any] = {"text": str(text), "media_type": "text/plain"}
    if metadata:
        meta_struct = struct_pb2.Struct()
        json_format.ParseDict(json.loads(json.dumps(metadata, default=str)), meta_struct)
        kw["metadata"] = meta_struct
    return Part(**kw)


def _normalize_proto_numbers(obj: Any) -> Any:
    """Convert protobuf Struct/Value whole-number floats (e.g. 1.0) back to Python int."""
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, float) and obj.is_integer():
        return int(obj)
    if isinstance(obj, dict):
        return {k: _normalize_proto_numbers(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalize_proto_numbers(v) for v in obj]
    return obj


def extract_part_data(part: Part) -> dict[str, Any] | None:
    """Extract a Python dict from an A2A ``Part`` (supporting structured ``data`` or JSON ``text``)."""
    which = part.WhichOneof("content")
    if which == "data":
        raw = _normalize_proto_numbers(json_format.MessageToDict(part).get("data"))
        if isinstance(raw, dict):
            return raw
        return {"value": raw} if raw is not None else None
    if which == "text":
        txt = (part.text or "").strip()
        if txt.startswith("{") and txt.endswith("}"):
            try:
                parsed = json.loads(txt)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                return None
    return None


def extract_message_payload(message: Message | None) -> tuple[str | None, dict[str, Any] | None, str]:
    """Extract ``(skill_id, data_dict, plain_text)`` from an incoming A2A ``Message``."""
    if message is None:
        return None, None, ""
    skill_id: str | None = None
    data_dict: dict[str, Any] | None = None
    text_parts: list[str] = []

    # Check message-level metadata first for an explicit skill routing key.
    if message.metadata and len(message.metadata.fields) > 0:
        meta_dict = json_format.MessageToDict(message.metadata)
        if isinstance(meta_dict.get("skill"), str):
            skill_id = meta_dict["skill"].strip() or None
        elif isinstance(meta_dict.get("skill_id"), str):
            skill_id = meta_dict["skill_id"].strip() or None

    # Walk message parts to capture structured data (or JSON-encoded text) and plain text.
    for part in message.parts:
        which = part.WhichOneof("content")
        if which == "data":
            extracted = extract_part_data(part)
            if isinstance(extracted, dict):
                data_dict = extracted
        elif which == "text":
            txt = (part.text or "").strip()
            if txt:
                if data_dict is None and txt.startswith("{") and txt.endswith("}"):
                    try:
                        parsed = json.loads(txt)
                        if isinstance(parsed, dict):
                            data_dict = parsed
                            continue
                    except ValueError:
                        pass
                text_parts.append(txt)

    # Fall back to the payload's skill field when metadata omitted it.
    if data_dict is not None and not skill_id:
        raw_skill = data_dict.get("skill") or data_dict.get("skill_id")
        if isinstance(raw_skill, str) and raw_skill.strip():
            skill_id = raw_skill.strip()

    return skill_id, data_dict, "\n".join(text_parts).strip()


# ---------------------------------------------------------------------------
# Strict Request & Response Models (Sec 5.1)
# ---------------------------------------------------------------------------
class _StrictRequest(BaseModel):
    """Base request model enforcing ``extra="forbid"`` to reject unknown fields."""

    model_config = ConfigDict(extra="forbid")


class ValidateInvoiceTaskInput(_StrictRequest):
    """Input payload for invoice validation, completeness, and ERP match skills."""

    skill: Literal["validate_invoice", "check_invoice_completeness", "verify_erp_match"] = "validate_invoice"
    invoice_id: str = Field(min_length=1, max_length=128)
    extracted: dict[str, Any]
    english_text: str = Field(default="", max_length=500_000)
    ocr_confidence: float | None = Field(default=None, ge=0.0, le=100.0)
    source_language: str | None = Field(default=None, max_length=32)
    translation_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    extraction_method: str | None = Field(default=None, max_length=64)
    review_cycle: int = Field(default=0, ge=0, le=20)
    version: int | None = Field(default=None, ge=1)
    idempotency_key: str | None = Field(default=None, max_length=128)

    @field_validator("extracted")
    @classmethod
    def _no_binary(cls, v: dict[str, Any]) -> dict[str, Any]:
        """Validate ``extracted`` contains no raw binary payloads or base64 data URIs."""
        _reject_binary_blobs(v)
        return v


class ValidateInvoiceTaskOutput(BaseModel):
    """Output payload for invoice validation results, discrepancies, and report paths."""

    invoice_id: str
    effective: dict[str, Any]
    corrections: list[dict[str, Any]] = Field(default_factory=list)
    data_discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    business_discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    erp_snapshot: dict[str, Any] = Field(default_factory=dict)
    version: int
    recommendation: str
    reasons: list[str] = Field(default_factory=list)
    summary: str = ""
    json_path: str
    html_path: str
    report: dict[str, Any] = Field(default_factory=dict)
    framework: str = "google-adk"


class CheckCompletenessTaskInput(_StrictRequest):
    """Input payload for checking extracted invoice field completeness."""

    skill: Literal["check_invoice_completeness"] = "check_invoice_completeness"
    invoice_id: str | None = Field(default=None, max_length=128)
    effective: dict[str, Any]
    ocr_confidence: float | None = Field(default=None, ge=0.0, le=100.0)
    english_text: str | None = Field(default=None, max_length=500_000)

    @field_validator("effective")
    @classmethod
    def _no_binary(cls, v: dict[str, Any]) -> dict[str, Any]:
        """Validate ``effective`` contains no raw binary payloads or base64 data URIs."""
        _reject_binary_blobs(v)
        return v


class CheckCompletenessTaskOutput(BaseModel):
    """Output payload returning completeness discrepancies found on an invoice."""

    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    framework: str = "google-adk"


class VerifyErpMatchTaskInput(_StrictRequest):
    """Input payload for verifying effective invoice fields against ERP records."""

    skill: Literal["verify_erp_match"] = "verify_erp_match"
    invoice_id: str | None = Field(default=None, max_length=128)
    effective: dict[str, Any]

    @field_validator("effective")
    @classmethod
    def _no_binary(cls, v: dict[str, Any]) -> dict[str, Any]:
        """Validate ``effective`` contains no raw binary payloads or base64 data URIs."""
        _reject_binary_blobs(v)
        return v


class VerifyErpMatchTaskOutput(BaseModel):
    """Output payload returning ERP discrepancies, snapshot, and enriched fields."""

    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    erp_snapshot: dict[str, Any] = Field(default_factory=dict)
    enriched_effective: dict[str, Any] = Field(default_factory=dict)
    framework: str = "google-adk"


class ChatTurn(_StrictRequest):
    """Single user or assistant turn included in audit query conversation history."""

    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class AuditQueryTaskInput(_StrictRequest):
    """Input payload for audit assistant Q&A and discrepancy explanation tasks."""

    skill: Literal["answer_audit_query", "explain_invoice_discrepancies", "ask_audit_assistant"] = "answer_audit_query"
    question: str = Field(min_length=1, max_length=4000)
    invoice_id: str | None = Field(default=None, max_length=128)
    vendor: str | None = Field(default=None, max_length=256)
    history: list[ChatTurn] = Field(default_factory=list, max_length=10)
    max_retries: int | None = Field(default=None, ge=1, le=5)
    idempotency_key: str | None = Field(default=None, max_length=128)


class AuditQueryTaskOutput(BaseModel):
    """Output payload for audit query answers, routing, citations, and reflection scores."""

    answer: str
    route: str
    answer_source: str
    citations: list[dict[str, Any]] = Field(default_factory=list)
    sql: str | None = None
    reflection_scores: dict[str, float] = Field(default_factory=dict)
    low_confidence: bool = False
    failed: bool = False
    attempts: int = 1
    framework: str = "google-adk"


class AuditInvoiceTaskInput(_StrictRequest):
    """Input payload for running an end-to-end invoice audit on an incoming file."""

    skill: Literal["audit_invoice"] = "audit_invoice"
    file_path: str = Field(min_length=1, max_length=1024)
    idempotency_key: str | None = Field(default=None, max_length=128)

    def resolved_confined_path(self) -> Path:
        """Validate ``file_path`` stays strictly inside ``INCOMING_DIR``."""
        try:
            return ensure_confined_path(self.file_path, allowed_roots=(get_settings().INCOMING_DIR,))
        except ToolValidationError as exc:
            raise ToolValidationError(f"audit_invoice file_path must reside inside INCOMING_DIR: {exc}") from None


class SubmitDecisionTaskInput(_StrictRequest):
    """Input payload for submitting a human-in-the-loop review decision on an invoice."""

    skill: Literal["submit_hitl_decision"] = "submit_hitl_decision"
    invoice_id: str = Field(min_length=1, max_length=128)
    decision: HumanDecision
    idempotency_key: str | None = Field(default=None, max_length=128)


class RevalidateTaskInput(_StrictRequest):
    """Input payload for requesting revalidation of an existing audited invoice."""

    skill: Literal["revalidate_invoice"] = "revalidate_invoice"
    invoice_id: str = Field(min_length=1, max_length=128)
    requested_by: str = Field(min_length=1, max_length=128)
    reason: str | None = Field(default=None, max_length=2000)
    idempotency_key: str | None = Field(default=None, max_length=128)


class AuditRunTaskOutput(BaseModel):
    """Output payload summarizing LangGraph invoice audit status and review state."""

    invoice_id: str | None = None
    thread_id: str = ""
    status: str | None = None
    awaiting_review: bool = False
    review: dict[str, Any] | None = None
    final_decision: str | None = None
    index_status: str | None = None
    errors: list[dict[str, Any]] = Field(default_factory=list)
    framework: str = "langgraph"


class PollEmailTaskInput(_StrictRequest):
    """Input payload for triggering an email inbox polling batch."""

    skill: Literal["poll_email_inboxes"] = "poll_email_inboxes"
    account_id: str | None = Field(default=None, max_length=128)
    batch_limit: int | None = Field(default=None, ge=1, le=2000)
    idempotency_key: str | None = Field(default=None, max_length=128)


class PollEmailTaskOutput(BaseModel):
    """Output payload summarizing email polling counts, errors, and elapsed duration."""

    account_id: str = "all"
    fetched: int = 0
    processed: int = 0
    saved_files: int = 0
    duplicates: int = 0
    discarded: int = 0
    transient_errors: int = 0
    skipped_existing: int = 0
    duration_ms: float = 0.0
    framework: str = "langgraph"
