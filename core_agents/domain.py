"""Domain models shared by the graph, the API and the repositories.

Field names follow the provided rules.yaml (invoice_no, qty, total, ...).

STATE RULE: LangGraph state holds only JSON-compatible values. Convert with
``model.model_dump(mode="json")`` before returning from a node and
re-validate with ``Model.model_validate(d)`` when reading. Decimals become
strings in JSON mode, so money keeps its exact value.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


# --------------------------------------------------------------- enums
class InvoiceStatus(StrEnum):
    """Lifecycle states of an invoice record across ingestion, validation, and HITL."""

    NEW = "new"  # in-graph only
    DUPLICATE = "duplicate"  # in-graph only
    EXTRACTED = "extracted"
    AWAITING_REVIEW = "awaiting_review"
    APPROVED = "approved"
    REJECTED = "rejected"
    AUTO_REJECTED = "auto_rejected"
    VALIDATION_ERROR = "validation_error"
    FAILED = "failed"


FINAL_STATUSES = {InvoiceStatus.APPROVED, InvoiceStatus.REJECTED, InvoiceStatus.AUTO_REJECTED}


class FileType(StrEnum):
    """Supported invoice file formats mapped from file extensions."""

    PDF = "pdf"
    DOCX = "docx"
    PNG = "png"
    TXT = "txt"


SUPPORTED_EXTENSIONS: dict[str, FileType] = {
    ".pdf": FileType.PDF,
    ".docx": FileType.DOCX,
    ".png": FileType.PNG,
    ".txt": FileType.TXT,
}


class Action(StrEnum):
    """What a discrepancy asks for (rules.yaml validation_policies vocabulary)."""

    REJECT = "reject"
    MANUAL_REVIEW = "manual_review"
    FLAG = "flag"
    INFO = "info"


ACTION_SEVERITY = {"reject": "critical", "manual_review": "major", "flag": "minor", "info": "info"}


class Recommendation(StrEnum):
    """Automated audit recommendation produced after data and ERP validation."""

    APPROVE = "approve"
    MANUAL_REVIEW = "manual_review"
    REJECT = "reject"


class HumanAction(StrEnum):
    """Reviewer actions accepted when resuming the human-in-the-loop interrupt."""

    APPROVE = "approve"
    REJECT = "reject"
    MANUAL_REVIEW = "manual_review"


class FinalDecision(StrEnum):
    """Terminal audit outcomes persisted once human review or auto-rejection completes."""

    APPROVED = "approved"
    REJECTED = "rejected"
    AUTO_REJECTED = "auto_rejected"


class SourceType(StrEnum):
    """Qdrant payload `source_type`."""

    INVOICE = "invoice"
    REPORT = "report"


# --------------------------------------------------------------- input
class EmailMetadata(BaseModel):
    """The .json that arrives with an invoice (e-mail envelope)."""

    model_config = ConfigDict(extra="ignore")
    sender: str | None = None
    subject: str | None = None
    received_timestamp: datetime | None = None
    language: str | None = None
    attachments: list[str] = Field(default_factory=list)
    # Additive traceability fields populated by EmailIngestionService (backward-compatible)
    account_id: str | None = None
    source_id: str | None = None
    message_id: str | None = None
    folder: str | None = None


class ExtractionResult(BaseModel):
    """Raw text extraction output along with extraction method, OCR confidence, and page count."""

    text: str
    method: str  # pdfplumber | tesseract | bedrock-vision | pdfplumber+tesseract | pdfplumber+vision | python-docx | plain-text
    ocr_confidence: float | None = None  # 0..100, only when OCR ran
    page_count: int | None = None


# --------------------------------------------------------------- invoice
class LineItem(BaseModel):
    """Single structured invoice line item with 1-based line number and exact Decimal amounts."""

    model_config = ConfigDict(extra="forbid")
    line_no: int = Field(ge=1)
    item_code: str | None = None
    description: str | None = None
    qty: Decimal | None = None
    unit_price: Decimal | None = None
    total: Decimal | None = None


class InvoiceHeader(BaseModel):
    """Structured top-level invoice header fields using exact Decimal monetary values."""

    model_config = ConfigDict(extra="forbid")
    invoice_no: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    po_number: str | None = None
    vendor_id: str | None = None
    vendor_name: str | None = None
    currency: str | None = None
    subtotal: Decimal | None = None
    tax_amount: Decimal | None = None
    total_amount: Decimal | None = None


class ExtractedInvoice(BaseModel):
    """Complete parsed invoice combining header, line items, and extraction provenance extras."""

    model_config = ConfigDict(extra="forbid")
    header: InvoiceHeader
    line_items: list[LineItem] = Field(default_factory=list)
    # invalid_fields: {"header.invoice_date": "31/31/2025"} values that could not be read
    # derived: {"vendor_id": "from PO PO-1004"} values filled in by the system
    extras: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique_line_numbers(self) -> ExtractedInvoice:
        """Reject invoices containing duplicate line_no entries across line_items."""
        nos = [li.line_no for li in self.line_items]
        if len(nos) != len(set(nos)):
            raise ValueError("line_items have duplicate line_no values")
        return self


# --------------------------------------------------------------- validation
class Discrepancy(BaseModel):
    """Single validation finding emitted by deterministic rules, ERP matching, or LLM review."""

    source: str  # "data" | "erp"
    check_code: str
    field_name: str | None = None
    line_no: int | None = None
    invoice_value: str | None = None
    erp_value: str | None = None
    deviation_pct: Decimal | None = None
    tolerance_pct: Decimal | None = None
    action: Action
    message: str

    @property
    def severity(self) -> str:
        """Map the discrepancy action to its display severity level."""
        return ACTION_SEVERITY[self.action.value]


# --------------------------------------------------------------- human in the loop
HEADER_FIELDS = set(InvoiceHeader.model_fields)
LINE_FIELDS = set(LineItem.model_fields) - {"line_no"}
FIELD_PATH_RE = re.compile(r"^(header\.(?P<h>[a-z_]+)|line_items\[(?P<n>\d+)\]\.(?P<l>[a-z_]+))$")


class Correction(BaseModel):
    """One corrected field. `line_items[N]` uses line_no (1-based), not a list index."""

    field_path: str = Field(examples=["header.total_amount", "line_items[2].qty"])
    corrected_value: str | None

    @field_validator("field_path")
    @classmethod
    def _valid_path(cls, v: str) -> str:
        """Validate field_path syntax and verify the target header or line-item field exists."""
        m = FIELD_PATH_RE.match(v)
        if not m:
            raise ValueError("field_path must look like header.<field> or line_items[<line_no>].<field>")
        if m.group("h") and m.group("h") not in HEADER_FIELDS:
            raise ValueError(f"unknown header field {m.group('h')!r}")
        if m.group("l") and m.group("l") not in LINE_FIELDS:
            raise ValueError(f"unknown line item field {m.group('l')!r}")
        return v


class HumanDecision(BaseModel):
    """Resume payload for the `human_decision` interrupt (also the API body)."""

    model_config = ConfigDict(extra="forbid")
    action: HumanAction
    reviewer: str = Field(min_length=1, max_length=128)
    comment: str | None = Field(None, max_length=4000)
    corrections: list[Correction] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def _corrections_only_for_manual_review(self) -> HumanDecision:
        """Ensure field corrections are supplied only for manual_review without duplicate paths."""
        if self.corrections and self.action != HumanAction.MANUAL_REVIEW:
            raise ValueError("corrections are only accepted with action=manual_review")
        paths = [c.field_path for c in self.corrections]
        if len(paths) != len(set(paths)):
            raise ValueError("each field_path may be corrected only once per submission")
        return self


class StoredCorrection(BaseModel):
    """Persisted append-only reviewer field correction tied to a review cycle."""

    field_path: str
    corrected_value: str | None
    review_cycle: int
    reviewer: str
    created_at: datetime


# --------------------------------------------------------------- RAG
class RetrievedChunk(BaseModel):
    """Vector search hit returned from Qdrant with similarity score and invoice metadata."""

    point_id: str
    score: float
    text: str
    invoice_id: str
    source_type: SourceType
    vendor: str | None = None
    language: str | None = None
    invoice_no: str | None = None
    po_number: str | None = None
    vendor_id: str | None = None
    file_name: str | None = None
    status: str | None = None


class IndexChunk(BaseModel):
    """Chunk payload prepared for upserting into the Qdrant vector collection."""

    point_id: UUID
    invoice_id: str
    chunk_text: str
    source_type: SourceType
    vendor: str | None
    language: str | None
    chunk_no: int
    invoice_no: str | None = None
    po_number: str | None = None
    vendor_id: str | None = None
    file_name: str | None = None
    status: str | None = None
