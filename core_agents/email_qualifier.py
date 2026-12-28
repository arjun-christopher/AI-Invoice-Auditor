"""Fast deterministic pre-filter and rules-aligned invoice qualification gate.

Two modes controlled via ``config/pipeline.yaml -> email_ingestion.intake_mode``:
  * ``fast`` (DEFAULT — sub-millisecond, zero-LLM hot path for 1,000+ emails/sec bursts):
      - Rejects empty mails, auto-submitted/OOO/bounce mails (without attachments),
        tiny inline signature logos, oversized/corrupt attachments, and obvious non-invoice
        text/PDFs/DOCX using fast multilingual billing + monetary signal matching.
      - Accepts scanned PDFs (no embedded text layer) and non-logo PNG invoice images
        cleanly WITHOUT running Tesseract twice — downstream ``FolderMonitor`` +
        ``workflows/ingestion/`` runs OCR + Bedrock parsing once!
  * ``llm`` (optional full pre-save qualification):
      - Evaluates parsed ``ExtractedInvoice`` against ``standard`` (spec-aligned HITL)
        or ``strict`` (all ``config/rules.yaml`` required header fields) gate before save.
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from pathlib import Path

import pdfplumber
from docx import Document
from PIL import Image

from config.rules import EmailIngestionCfg, Rules
from core_agents.domain import SUPPORTED_EXTENSIONS, ExtractedInvoice
from integrations.email_providers.schemas import (
    AttachmentDisposition,
    NormalizedAttachment,
    NormalizedEmail,
)

# Multilingual invoice / billing keywords (EN, DE, ES, FR, IT, NL, PT)
_INVOICE_SIGNALS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "invoice_keyword",
        re.compile(
            r"\b(?:invoice(?:\s*(?:no\.?|num(?:ber)?|#|id|:|\s+[A-Z0-9][A-Z0-9\-/]{1,}))?"
            r"|tax\s+invoice|proforma\s+invoice|commercial\s+invoice"
            r"|rechnung(?:snummer)?|factura(?:\s*(?:n[oº°.]?))?|facture|fattura|factuur|fatura"
            r"|credit\s+note|debit\s+note|gutschrift|nota\s+de\s+cr[eé]dito"
            r"|inv[-_ ]?\d{2,}|re[-_ ]\d{4}[-_ ]\d+)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "po_keyword",
        re.compile(
            r"\b(?:po\s*(?:no\.?|number|#|:|-)|p\.o\.|purchase\s+order|bestell(?:ung|nummer)"
            r"|orden\s+de\s+compra|pedido|bon\s+de\s+commande|ordine\s+di\s+acquisto)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "party_keyword",
        re.compile(
            r"\b(?:bill\s+to|billed\s+to|invoice\s+to|payable\s+to|remit\s+to|sold\s+to"
            r"|vendor(?:\s*(?:id|name|:))?|supplier|vend-\d+|lieferant|proveedor|fournisseur)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "subtotal_or_tax",
        re.compile(
            r"\b(?:sub\s*-?\s*total|zwischensumme|nettobetrag|vat\b|gst\b|mwst\b|ust\b|iva\b|tva\b|btw\b"
            r"|tax\s*(?:amount|total|:|\()|sales\s+tax)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "total_keyword",
        re.compile(
            r"\b(?:total\s*(?:amount(?:\s+due)?|due|payable|incl(?:uding)?\.?\s*tax|excl(?:uding)?\.?\s*tax|:)"
            r"|amount\s+due|balance\s+due|grand\s+total|gesamtbetrag|endbetrag|importe\s+total"
            r"|montant\s+total|totale\s+dovuto|totaalbedrag)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "line_item_keyword",
        re.compile(
            r"\b(?:unit\s+price|qty\b|quantity|menge|cantidad|quantit[eé]|item\s+code"
            r"|sku[-_ ]\d+|line\s+total|einzelpreis|precio\s+unitario)\b",
            re.IGNORECASE,
        ),
    ),
)

_MONETARY_RE = re.compile(
    r"(?:[$€£₹¥]\s*\d[\d,.]*"
    r"|\d[\d,.]*\s*[$€£₹¥]"
    r"|\b(?:USD|EUR|GBP|INR|VND|JPY|CAD|AUD|CHF|SGD|CNY|MXN)\b\s*\d[\d,.]*"
    r"|\d[\d,.]*\s*\b(?:USD|EUR|GBP|INR|VND|JPY|CAD|AUD|CHF|SGD|CNY|MXN)\b"
    r"|\b(?:sub\s*-?\s*total|total|tax|vat|gst|mwst|iva|amount(?:\s+due)?|gesamtbetrag|importe|montant|price)\b"
    r"[^a-z\n]{0,20}\d[\d,.]*)",
    re.IGNORECASE,
)

_AUTO_SUBMITTED_BLOCK_VALUES = frozenset({"auto-replied", "auto-notified", "auto-generated"})
_PRECEDENCE_BLOCK_VALUES = frozenset({"bulk", "list", "junk", "auto_reply"})


@dataclass(frozen=True)
class QualificationDecision:
    """Outcome of attachment or invoice qualification with reason code and missing fields."""

    qualified: bool
    reason: str
    missing_fields: list[str] = field(default_factory=list)


def is_auto_submitted(email: NormalizedEmail) -> bool:
    """Detect OOO / automated bounce / mailing-list headers."""
    h = email.headers or {}
    auto_sub = (h.get("auto-submitted") or "").strip().lower()
    if auto_sub and auto_sub != "no" and (auto_sub in _AUTO_SUBMITTED_BLOCK_VALUES or auto_sub.startswith("auto-")):
        return True
    if (h.get("x-autoreply") or "").strip().lower() in ("yes", "true", "1"):
        return True
    prec = (h.get("precedence") or "").strip().lower()
    if prec in _PRECEDENCE_BLOCK_VALUES:
        return True
    return False


def looks_like_invoice_text(text: str, *, subject: str | None = None) -> tuple[bool, str]:
    """Sub-millisecond multilingual billing/invoice detector (zero LLM cost).

    Requires BOTH a monetary signal AND genuine invoice/billing structural signals
    (either an explicit invoice/PO header keyword OR >= 2 independent billing signals).
    """
    combined = f"{subject or ''}\n{text or ''}".strip()
    if not combined:
        return False, "empty_text"
    if not _MONETARY_RE.search(combined):
        return False, "no_monetary_signal"
    matched = {name for name, pat in _INVOICE_SIGNALS if pat.search(combined)}
    if "invoice_keyword" in matched and (len(matched) >= 2 or _MONETARY_RE.search(text or "")):
        return True, "matched_invoice_signals"
    if len(matched) >= 2:
        return True, "matched_billing_signals"
    return False, "no_invoice_signals"


def is_likely_inline_logo(
    att: NormalizedAttachment,
    *,
    min_inline_image_bytes: int,
    has_other_supported_attachments: bool,
) -> bool:
    """Filter out tiny inline signature logos & tracking pixels while keeping scanned screenshots."""
    ext = Path(att.filename).suffix.lower()
    if ext != ".png":
        return False
    if att.content_disposition != AttachmentDisposition.INLINE:
        return False
    if att.size_bytes < min_inline_image_bytes:
        return True
    # Inline image with Content-ID when a real PDF/DOCX/TXT attachment is already present -> logo
    if att.content_id and has_other_supported_attachments:
        return True
    return False


def fast_inspect_attachment(
    att: NormalizedAttachment,
    *,
    max_file_bytes: int,
    subject: str | None = None,
) -> QualificationDecision:
    """Sub-millisecond / fast deterministic integrity + invoice check for attachments.

    * Rejects empty, oversized, unsupported, and corrupt/encrypted attachments.
    * For digital text-layer PDFs, DOCX, and TXT: verifies multilingual invoice signals
      so non-invoice documents (e.g. Terms & Conditions PDF) are discarded immediately.
    * For scanned PDFs (no embedded text layer) and valid PNG images: verifies image/PDF
      validity and accepts them WITHOUT running slow OCR here (downstream ``FolderMonitor``
      + ``workflows/ingestion/`` performs OCR once, avoiding double-OCR).
    """
    ext = Path(att.filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        return QualificationDecision(False, f"unsupported_extension:{ext or 'none'}")
    if att.size_bytes <= 0 or not att.content:
        return QualificationDecision(False, "empty_attachment")
    if att.size_bytes > max_file_bytes:
        return QualificationDecision(False, "oversized_attachment")

    if ext == ".txt":
        raw = att.content
        if not raw.startswith((b"\xff\xfe", b"\xfe\xff")) and b"\x00" in raw:
            return QualificationDecision(False, "corrupt_attachment")
        try:
            text = raw.decode("utf-16") if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", errors="replace")
        text = text.strip()
        if not text:
            return QualificationDecision(False, "empty_attachment")
        ok, why = looks_like_invoice_text(text, subject=subject)
        return QualificationDecision(ok, "fast_txt_qualified" if ok else f"non_invoice:{why}")

    if ext == ".png":
        if not att.content.startswith(b"\x89PNG\r\n\x1a\n"):
            return QualificationDecision(False, "corrupt_attachment")
        try:
            with Image.open(io.BytesIO(att.content)) as img:
                img.verify()
        except Exception:  # noqa: BLE001
            return QualificationDecision(False, "corrupt_attachment")
        return QualificationDecision(True, "fast_png_scan_accepted")

    if ext == ".docx":
        if not att.content.startswith(b"PK\x03\x04"):
            return QualificationDecision(False, "corrupt_attachment")
        try:
            doc = Document(io.BytesIO(att.content))
            parts: list[str] = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            for tbl in doc.tables:
                for row in tbl.rows:
                    cells = [c.text.strip() for c in row.cells if c.text.strip()]
                    if cells:
                        parts.append(" ".join(cells))
            text = "\n".join(parts).strip()
        except Exception:  # noqa: BLE001
            return QualificationDecision(False, "corrupt_attachment")
        if not text:
            return QualificationDecision(False, "empty_attachment")
        ok, why = looks_like_invoice_text(text, subject=subject)
        return QualificationDecision(ok, "fast_docx_qualified" if ok else f"non_invoice:{why}")

    if ext == ".pdf":
        if not att.content.lstrip().startswith(b"%PDF-"):
            return QualificationDecision(False, "corrupt_attachment")
        try:
            with pdfplumber.open(io.BytesIO(att.content)) as pdf:
                if not pdf.pages:
                    return QualificationDecision(False, "corrupt_attachment")
                # Inspect up to first 3 pages for fast digital text layer
                texts: list[str] = []
                for page in pdf.pages[:3]:
                    t = (page.extract_text() or "").strip()
                    if t:
                        texts.append(t)
        except Exception:  # noqa: BLE001
            return QualificationDecision(False, "corrupt_attachment")

        joined = "\n".join(texts).strip()
        if len(joined.replace(" ", "")) < 25:
            # Scanned PDF without embedded text layer: accept cleanly without double-OCR
            return QualificationDecision(True, "fast_pdf_scan_accepted")
        ok, why = looks_like_invoice_text(joined, subject=subject)
        return QualificationDecision(ok, "fast_pdf_digital_qualified" if ok else f"non_invoice:{why}")

    return QualificationDecision(False, f"unsupported_extension:{ext}")


def qualify_invoice_candidate(
    extracted: ExtractedInvoice,
    *,
    rules: Rules,
    cfg: EmailIngestionCfg,
) -> QualificationDecision:
    """Validate a parsed ``ExtractedInvoice`` against ``standard`` or ``strict`` intake gate."""
    h = extracted.header

    if cfg.qualification_mode == "strict":
        missing: list[str] = []
        for field_name in rules.required_fields.header:
            if getattr(h, field_name, None) in (None, ""):
                missing.append(field_name)
        if not extracted.line_items:
            missing.append("line_items")
        if missing:
            return QualificationDecision(
                qualified=False,
                reason=f"missing_required_details:{','.join(missing)}",
                missing_fields=missing,
            )
        return QualificationDecision(qualified=True, reason="strict_qualified")

    # Standard mode (Spec Sec 3.4 aligned: allow single missing field to reach HITL review)
    has_ref = bool(h.invoice_no or h.po_number)
    has_amount = h.total_amount is not None or any(
        (li.total is not None or li.unit_price is not None) for li in extracted.line_items
    )
    has_party_or_context = bool(h.vendor_name or h.vendor_id or h.currency or h.invoice_date)

    missing_std: list[str] = []
    if not has_ref:
        missing_std.append("invoice_no_or_po_number")
    if not has_amount:
        missing_std.append("total_amount_or_line_amounts")
    if not has_party_or_context:
        missing_std.append("vendor_or_context")

    if missing_std:
        return QualificationDecision(
            qualified=False,
            reason=f"missing_required_details:{','.join(missing_std)}",
            missing_fields=missing_std,
        )
    return QualificationDecision(qualified=True, reason="standard_qualified")
