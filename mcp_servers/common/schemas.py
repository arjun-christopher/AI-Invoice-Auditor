"""Strict JSON-safe Pydantic v2 DTOs, path-confinement guards, and typed MCP errors.

All FastMCP tools accept and return pure JSON-serializable Pydantic models —
zero LangGraph ``State`` dicts, zero ``Command`` objects, zero raw binary blobs,
and zero raw embedding arrays cross the MCP boundary.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from config.config import get_settings
from config.logging_utils import sanitize_log_message

# ---------------------------------------------------------------------------
# Typed MCP errors & safe wire serialization (never leaks stack traces / DSNs)
# ---------------------------------------------------------------------------
_ERR_TAG_RE = re.compile(r"^\[([A-Za-z0-9_]+)\]\s*(.*)$", re.DOTALL)


class MCPToolError(RuntimeError):
    """Base typed MCP error."""

    code: str = "MCPToolError"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        """Store an optional error code and initialize the exception with a sanitized, truncated message."""
        if code:
            self.code = code
        super().__init__(sanitize_log_message(str(message))[:1000])


class ToolValidationError(MCPToolError, ValueError):
    """Raised when MCP tool input arguments fail validation or path confinement checks."""

    code = "ToolValidationError"


class ScopeAuthorizationError(MCPToolError, PermissionError):
    """Raised when a caller role lacks one or more scopes required to invoke an MCP tool."""

    code = "ScopeAuthorizationError"


class DependencyUnavailableError(MCPToolError):
    """Raised when an external or downstream dependency required by a tool is unavailable."""

    code = "DependencyUnavailableError"


class DuplicateInvoiceMCPError(MCPToolError):
    """Raised when an invoice checksum matches an already ingested active invoice."""

    code = "DuplicateInvoiceError"


class ExtractionMCPError(MCPToolError):
    """Raised when text or OCR extraction from an invoice document fails."""

    code = "ExtractionError"


def encode_mcp_error(code: str, message: str) -> str:
    """Sanitize, flatten, truncate, and prefix an error message as ``[Code] message`` for wire transport."""
    clean = sanitize_log_message(str(message)).replace("\n", " ").strip()[:1000]
    return f"[{code}] {clean}"


def decode_mcp_error(raw_message: str) -> tuple[str, str]:
    """Parse ``[ErrorCode] message`` emitted by FastMCP middleware."""
    text = str(raw_message or "").strip()
    m = _ERR_TAG_RE.match(text)
    if m:
        return m.group(1), m.group(2).strip()
    return "MCPToolError", text


# ---------------------------------------------------------------------------
# Path confinement helper (INCOMING_DIR / PROCESSED_DIR / FAILED_DIR / METADATA_DIR / REPORTS_DIR)
# ---------------------------------------------------------------------------
def ensure_confined_path(
    file_path: str | Path,
    *,
    allowed_roots: tuple[Path, ...] | None = None,
) -> Path:
    """Resolve ``file_path`` and verify it resides within an allowed volume directory."""
    raw = str(file_path or "").strip()
    if not raw or "\x00" in raw:
        raise ToolValidationError("file_path must be a non-empty valid path")
    candidate = Path(raw).resolve()
    if allowed_roots is None:
        s = get_settings()
        allowed_roots = (
            s.INCOMING_DIR,
            s.PROCESSED_DIR,
            s.FAILED_DIR,
            s.METADATA_DIR,
            s.REPORTS_DIR,
        )
    resolved_roots = [r.resolve() for r in allowed_roots]
    for root in resolved_roots:
        if candidate == root or root in candidate.parents:
            return candidate
    raise ToolValidationError(
        f"path escapes allowed data/report roots: {Path(raw).name}"
    )


# ---------------------------------------------------------------------------
# Base strict DTO
# ---------------------------------------------------------------------------
class StrictDTO(BaseModel):
    """Base Pydantic DTO that rejects unknown extra fields across the MCP boundary."""

    model_config = ConfigDict(extra="forbid")


# ===========================================================================
# Domain Server 1: mcp-document DTOs
# ===========================================================================
class IncomingFileInfo(StrictDTO):
    """Metadata describing a single candidate file discovered in INCOMING_DIR."""

    path: str
    name: str
    ext: str
    size_bytes: int = Field(ge=0)
    mtime: float | None = None


class ScanIncomingOutput(StrictDTO):
    """Result payload for ``doc.scan_incoming`` listing discovered incoming files."""

    stable_files: list[IncomingFileInfo] = Field(default_factory=list)


class ChecksumDedupOutput(StrictDTO):
    """Result payload for ``doc.compute_checksum_and_dedup`` with file metadata and duplicate status."""

    file_name: str
    ext: str
    file_type: str
    checksum: str
    size_bytes: int = Field(ge=0)
    is_duplicate: bool = False
    duplicate_of: str | None = None


class AttachMetadataOutput(StrictDTO):
    """Result payload for ``doc.attach_email_metadata`` containing matched email metadata, if any."""

    email_metadata: dict[str, Any] | None = None


class ArchiveFileOutput(StrictDTO):
    """Result payload for ``doc.archive_file`` returning the destination file path."""

    new_path: str


class ExtractInvoiceTextOutput(StrictDTO):
    """Result payload for ``doc.extract_invoice_text`` containing extracted text and OCR details."""

    text: str
    method: str
    ocr_confidence: float | None = None
    page_count: int | None = None


class DetectLanguageOutput(StrictDTO):
    """Result payload for ``doc.detect_language`` with detected ISO language code and confidence."""

    source_language: str
    language_confidence: float = Field(ge=0.0, le=1.0)


class TranslateToEnglishOutput(StrictDTO):
    """Result payload for ``doc.translate_to_english`` with English text, confidence, and model name."""

    translated_text: str
    confidence: float = Field(ge=0.0, le=1.0)
    model: str


class ParseInvoiceFieldsOutput(StrictDTO):
    """Result payload for ``doc.parse_invoice_fields`` containing structured invoice fields."""

    extracted: dict[str, Any]


class PersistIngestedInvoiceOutput(StrictDTO):
    """Result payload for ``doc.persist_ingested_invoice`` reporting persistence or duplicate status."""

    status: Literal["extracted", "duplicate"]
    duplicate_of: str | None = None


class PollEmailInboxesOutput(StrictDTO):
    """Result payload for ``doc.poll_email_inboxes`` summarizing inbox polling counters and duration."""

    account_id: str = "all"
    fetched: int = Field(default=0, ge=0)
    processed: int = Field(default=0, ge=0)
    saved_files: int = Field(default=0, ge=0)
    duplicates: int = Field(default=0, ge=0)
    discarded: int = Field(default=0, ge=0)
    transient_errors: int = Field(default=0, ge=0)
    skipped_existing: int = Field(default=0, ge=0)
    duration_ms: float = Field(default=0.0, ge=0.0)


class ListEmailAccountsOutput(StrictDTO):
    """Result payload for ``doc.list_email_accounts`` reporting IMAP enablement and account statuses."""

    enabled: bool = False
    count: int = Field(default=0, ge=0)
    accounts: list[dict[str, Any]] = Field(default_factory=list)


class ListEmailMessagesOutput(StrictDTO):
    """Result payload for ``doc.list_email_messages`` returning paginated email audit records."""

    count: int = Field(default=0, ge=0)
    messages: list[dict[str, Any]] = Field(default_factory=list)


# ===========================================================================
# Domain Server 2: mcp-validation DTOs
# ===========================================================================
class ApplyCorrectionsOutput(StrictDTO):
    """Result payload for ``val.apply_human_corrections`` with merged invoice fields and applied edits."""

    effective: dict[str, Any]
    corrections: list[dict[str, Any]] = Field(default_factory=list)


class CheckInvoiceDataOutput(StrictDTO):
    """Result payload for ``val.check_invoice_data`` listing structural and numeric discrepancies."""

    discrepancies: list[dict[str, Any]] = Field(default_factory=list)


class LookupErpRecordsOutput(StrictDTO):
    """Result payload for ``val.lookup_erp_records`` containing fetched PO, vendor, and SKU records."""

    po: dict[str, Any] | None = None
    vendor: dict[str, Any] | None = None
    skus: dict[str, dict[str, Any] | None] = Field(default_factory=dict)


class ValidateAgainstErpOutput(StrictDTO):
    """Result payload for ``val.validate_against_erp`` with ERP discrepancies, snapshot, and enriched data."""

    discrepancies: list[dict[str, Any]] = Field(default_factory=list)
    erp_snapshot: dict[str, Any] = Field(default_factory=dict)
    enriched_effective: dict[str, Any]


class DecideBuildReportOutput(StrictDTO):
    """Result payload for ``val.decide_and_build_report`` containing the audit decision and report paths."""

    version: int = Field(ge=1)
    recommendation: str
    reasons: list[str] = Field(default_factory=list)
    summary: str
    json_path: str
    html_path: str
    report: dict[str, Any]


class PersistReportOutput(StrictDTO):
    """Result payload for ``val.persist_report_and_invalidate`` with the stored report ID and status."""

    report_id: int
    status: Literal["awaiting_review"] = "awaiting_review"


class RecordHumanDecisionOutput(StrictDTO):
    """Result payload for ``val.record_human_decision`` summarizing the recorded review outcome."""

    status: str
    final_decision: str | None = None
    final_decision_reason: str | None = None


# ===========================================================================
# Domain Server 3: mcp-rag DTOs
# ===========================================================================
class IndexInvoiceOutput(StrictDTO):
    """Result payload for ``rag.index_invoice`` reporting the count of indexed vector points."""

    index_status: Literal["indexed"]
    indexed_points: int = Field(ge=0)


class IndexStatsOutput(StrictDTO):
    """Result payload for ``rag.get_index_stats`` reporting Qdrant collection name and point count."""

    collection: str
    points: int = Field(ge=0)


class CacheLookupOutput(StrictDTO):
    """Result payload for ``rag.cache_lookup`` containing the cache key, hit flag, and cached payload."""

    cache_key: str
    hit: bool
    payload: dict[str, Any] | None = None


class CacheStoreOutput(StrictDTO):
    """Result payload for ``rag.cache_store`` confirming whether the entry was cached."""

    stored: bool = True


class ContextualizeRouteOutput(StrictDTO):
    """Result payload for ``rag.contextualize_and_route`` with rewritten question and target route."""

    standalone_question: str
    was_contextualized: bool = False
    default_reply: str | None = None
    route: Literal["sql", "rag", "assistant"] = "rag"
    route_reason: str = ""


class GenerateRunSqlOutput(StrictDTO):
    """Result payload for ``rag.generate_and_run_sql`` containing executed SQL, rows, or error details."""

    sql: str | None = None
    rows: list[dict[str, Any]] = Field(default_factory=list)
    error: str | None = None


class RetrieveChunksOutput(StrictDTO):
    """Result payload for ``rag.retrieve_chunks`` containing retrieved document chunks and SQL context."""

    chunks: list[dict[str, Any]] = Field(default_factory=list)
    sql_context: dict[str, Any] | None = None


class RerankAugmentOutput(StrictDTO):
    """Result payload for ``rag.rerank_and_augment`` with formatted context, citations, and raw chunks."""

    context: str
    citations: list[dict[str, Any]] = Field(default_factory=list)
    context_chunks: list[str] = Field(default_factory=list)


class SynthesizeAnswerOutput(StrictDTO):
    """Result payload for ``rag.synthesize_answer`` containing the generated answer and provenance."""

    answer: str
    answer_source: Literal["rag", "sql", "cache"]
    rag_prompt: str | None = None
    llm_cache_hit: bool = False


class EvaluateRewriteOutput(StrictDTO):
    """Result payload for ``rag.evaluate_and_rewrite`` with faithfulness scores and optional rewritten query."""

    passed: bool = True
    scores: dict[str, float] = Field(default_factory=dict)
    rewritten_query: str | None = None
