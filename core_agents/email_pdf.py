"""Zero-dependency deterministic PDF 1.4 renderer & safe HTML sanitizer for email invoices.

Design guarantees:
  * ZERO headless browsers, ZERO external URL fetches (no SSRF from tracking pixels),
    ZERO JS execution, and ZERO XML external entity (XXE) parsing.
  * Strips invisible Unicode control / bidi spoofing characters (aligned with RAI AP-02).
  * Byte-deterministic PDF output: embeds NO runtime ``datetime.now()`` timestamps or
    random IDs so resending an identical body-only invoice email produces the EXACT
    same BLAKE3 checksum for reliable deduplication.
  * Embedded WinAnsiEncoding Helvetica text layer ensures ``pdfplumber`` in
    ``core_agents/extraction.py`` extracts 100% lossless text with ZERO OCR needed.
"""
from __future__ import annotations

import html as html_lib
import re
from datetime import datetime
from html.parser import HTMLParser
from typing import Any

from core_agents.domain import ExtractedInvoice
from core_agents.report_pdf import (
    CONTENT_W,
    MARGIN_BOTTOM,
    MARGIN_X,
    PAGE_W,
    _PdfBuilder,
    _wrap,
)

# Invisible Unicode control / zero-width / bidi override / tag-block chars (prompt-injection / spoofing hygiene)
_INVISIBLE_CHARS_RE = re.compile(
    r"[\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180e"
    r"\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff"
    r"\x00-\x08\x0b\x0c\x0e-\x1f\x7f"
    r"\U000e0000-\U000e007f]"
)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def strip_invisible_text(text: str) -> str:
    """Remove zero-width, bidi-override, and non-printable control characters."""
    if not text:
        return ""
    cleaned = _INVISIBLE_CHARS_RE.sub("", text)
    return cleaned.replace("\r\n", "\n").replace("\r", "\n")


class _SafeHtmlTextExtractor(HTMLParser):
    """Stdlib HTML-to-structured-text converter preserving invoice tables & line breaks."""

    _SKIP_TAGS = frozenset({"script", "style", "head", "noscript", "template", "svg", "iframe"})
    _BLOCK_TAGS = frozenset({
        "p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6",
        "table", "thead", "tbody", "tfoot", "section", "article", "header", "footer", "hr",
    })
    _CELL_TAGS = frozenset({"td", "th"})

    def __init__(self) -> None:
        """Initialize the HTML parser state for skip tracking and table row assembly."""
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []
        self._in_row = False
        self._cell_count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Emit structural separators for block/table/list tags and skip ignored subtrees."""
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t == "tr":
            self._in_row = True
            self._cell_count = 0
            self._parts.append("\n")
        elif t in self._CELL_TAGS:
            if self._cell_count > 0:
                self._parts.append(" | ")
            self._cell_count += 1
        elif t == "br":
            self._parts.append("\n")
        elif t == "li":
            self._parts.append("\n- ")
        elif t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        """Close ignored tag depths and append newlines after rows and block elements."""
        t = tag.lower()
        if t in self._SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth > 0:
            return
        if t == "tr":
            self._in_row = False
            self._parts.append("\n")
        elif t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        """Accumulate visible text segments when outside skipped tag subtrees."""
        if self._skip_depth > 0 or not data:
            return
        self._parts.append(data)

    def get_text(self) -> str:
        """Unescape entities, strip invisible characters, and collapse extra whitespace."""
        raw = html_lib.unescape("".join(self._parts))
        cleaned = strip_invisible_text(raw)
        lines = [_MULTI_SPACE_RE.sub(" ", ln).strip() for ln in cleaned.split("\n")]
        joined = "\n".join(lines)
        return _MULTI_NEWLINE_RE.sub("\n\n", joined).strip()


def html_to_clean_text(html_content: str) -> str:
    """Convert raw HTML email body to clean, safe, structured plain text."""
    if not html_content or not html_content.strip():
        return ""
    parser = _SafeHtmlTextExtractor()
    parser.feed(html_content)
    parser.close()
    return parser.get_text()


def _fmt_money(val: Any) -> str:
    """Format an optional numeric/Decimal amount as a string, or '-' when missing."""
    if val is None:
        return "-"
    return str(val)


def render_email_body_pdf(
    body_text: str,
    *,
    sender: str | None = None,
    subject: str | None = None,
    received_at: datetime | None = None,
    extracted: ExtractedInvoice | None = None,
) -> bytes:
    """Render a body-only invoice email into a deterministic, print-ready PDF 1.4.

    Byte-identical across repeated calls with identical arguments (no runtime timestamps
    or random IDs are embedded). ``pdfplumber`` reads back 100% of the text losslessly.
    """
    clean_body = strip_invisible_text(body_text or "").strip()
    if not clean_body:
        raise ValueError("cannot render empty email body to PDF")

    pdf = _PdfBuilder()

    # Header band
    pdf.text(MARGIN_X, pdf.y, "EMAIL INVOICE DOCUMENT", size=14.0, bold=True, gray=0.0)
    pdf.y -= 16
    pdf.line(MARGIN_X, pdf.y, PAGE_W - MARGIN_X, pdf.y, width=1.2, gray=0.1)
    pdf.y -= 14

    # Deterministic envelope metadata block (strictly from email fields, zero wall-clock time)
    meta_rows: list[tuple[str, str]] = []
    if sender:
        meta_rows.append(("From", strip_invisible_text(sender)))
    if subject:
        meta_rows.append(("Subject", strip_invisible_text(subject)))
    if received_at is not None:
        meta_rows.append(("Date", received_at.isoformat()))

    if extracted is not None:
        h = extracted.header
        if h.invoice_no:
            meta_rows.append(("Invoice No", h.invoice_no))
        if h.invoice_date:
            meta_rows.append(("Invoice Date", str(h.invoice_date)))
        if h.po_number:
            meta_rows.append(("PO Number", h.po_number))
        if h.vendor_name:
            meta_rows.append(("Vendor", h.vendor_name))
        if h.vendor_id:
            meta_rows.append(("Vendor ID", h.vendor_id))
        if h.currency:
            meta_rows.append(("Currency", h.currency))
        if h.total_amount is not None:
            meta_rows.append(("Total Amount", _fmt_money(h.total_amount)))

    if meta_rows:
        for label, val in meta_rows:
            line_text = f"{label}: {val}"
            for wrapped in _wrap(line_text, CONTENT_W, size=9.0, bold=False):
                pdf.ensure_space(13)
                pdf.text(MARGIN_X, pdf.y, wrapped, size=9.0, bold=(label in ("Invoice No", "Total Amount")), gray=0.08)
                pdf.y -= 12.5
        pdf.y -= 6

    # Optional structured line items table when pre-parsed
    if extracted is not None and extracted.line_items:
        pdf.section_heading("Invoice Line Items")
        headers = ["#", "Item Code", "Description", "Qty", "Unit Price", "Total"]
        widths = [24.0, 74.0, 215.0, 48.0, 74.0, 76.28]
        rows = [
            [
                str(li.line_no),
                li.item_code or "-",
                li.description or "-",
                _fmt_money(li.qty),
                _fmt_money(li.unit_price),
                _fmt_money(li.total),
            ]
            for li in extracted.line_items
        ]
        pdf.draw_table(headers, rows, widths, aligns=["left", "left", "left", "right", "right", "right"])
        pdf.y -= 8

    # Full normalized body text (preserves every original invoice line/number for downstream parser)
    pdf.section_heading("Invoice Content")
    body_size = 9.0
    line_height = 12.5
    for para in clean_body.split("\n"):
        if not para.strip():
            pdf.y -= 6
            if pdf.y < MARGIN_BOTTOM + 12:
                pdf.new_page()
            continue
        for wrapped in _wrap(para, CONTENT_W, size=body_size, bold=False):
            pdf.ensure_space(line_height + 2)
            pdf.text(MARGIN_X, pdf.y, wrapped, size=body_size, bold=False, gray=0.05)
            pdf.y -= line_height

    return pdf.to_bytes()
